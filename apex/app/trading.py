"""The trading desk: live trades, open and closed positions, P&L and win rates (HL_EDGE section 84). Read only.

Three sources, each the most direct one there is:
- the live account (Hyperliquid testnet today, mainnet once armed): its own fills from Hyperliquid's public info endpoint,
  with the exchange's closed P&L and fee on every fill, and its open positions with entry and unrealised P&L;
- each paper book: rebuilt from the fills in its journal at average cost. The rebuilt holdings match each book's paper
  venue exactly (checked 2026-11-16 on stack, stack_max and stack_combo). Funding and fees are not in these per-trade
  figures; they are in the book's equity;
- each strategy scored forward: its daily net returns, so its win rate is the share of days that made money.

A closed position is a position that went back to zero (or flipped). Its P&L is everything realised on it from the
fill that opened it to the fill that closed it.
"""
from __future__ import annotations

import bisect
from concurrent.futures import ThreadPoolExecutor
import hashlib
import calendar
import json
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from apex.fsutil import replace_retry
from . import data as D

EPS_USD = 1.0          # a position worth less than this is closed
RAW: Dict[tuple, tuple] = {}   # (address, testnet) -> (fills, funding), for the accounting export
# The owner (2026-11-16): the testnet win rate counts from yesterday, 15 November, midnight in Bali (UTC+8). Earlier fills were
# other runners' and set-up passes. state/app/desk.json {"testnet_since": "..."} moves it; mainnet counts from its first fill.
TESTNET_SINCE = "2026-11-14T16:00:00Z"


_MS_MAX = 32_503_680_000_000          # 3000-01-01T00:00:00Z: a later time is not one this system wrote, and gmtime/strftime cannot render it everywhere


def _cap_ms(ms: int) -> Optional[int]:
    return ms if ms < _MS_MAX else None


def parse_ms(v) -> Optional[int]:
    """Epoch milliseconds from a time as people and programs write it: "2026-11-18T02:11:00Z", "+00:00" or any other offset, with or
    without milliseconds, a space for the T, or a number of seconds or milliseconds. None when it cannot be read. A stamp without a
    zone is UTC, as everything this system writes is."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):         # inf (a hand-written 1e999 parses to it) used to raise OverflowError
            return None
        return _cap_ms(int(v if v > 1e11 else v * 1000)) if v > 0 else None
    t = str(v).strip()
    if not t:
        return None
    try:
        x = float(t)
        if not math.isfinite(x):
            return None
        return _cap_ms(int(x if x > 1e11 else x * 1000)) if x > 0 else None
    except ValueError:
        pass
    from datetime import datetime, timezone
    t = re.sub(r"[zZ]$", "+00:00", t)
    if " " in t and "T" not in t:
        t = t.replace(" ", "T", 1)
    t = re.sub(r"\s*(UTC|GMT)$", "+00:00", t)
    t = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", t)          # +0800 -> +08:00
    t = re.sub(r"(\.\d{6})\d+", r"\1", t)                    # more than microseconds
    for cand in (t, t[:19]):
        try:
            d = datetime.fromisoformat(cand)
        except ValueError:
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        try:
            return _cap_ms(int(round(d.timestamp() * 1000)))
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(0, int(ms)) / 1000))   # Windows cannot format a time before 1970


def track_reset(testnet: bool) -> dict:
    """Where the live account's count starts: {"since": "YYYY-MM-DDTHH:MM:SSZ" in UTC or None, "ms", "explicit": the owner set it in
    state/app/desk.json, "error": what was written there when it could not be read}. Whatever form the time was written in, it is handed
    on in one form, to the whole second, so every reader compares the same instant."""
    if not testnet:
        return {"since": None, "ms": 0, "explicit": False, "error": None}
    v = _jload_cached(D.APP / "desk.json").get("testnet_since")
    ms = parse_ms(v) if v else None
    if ms is None:
        return {"since": TESTNET_SINCE, "ms": parse_ms(TESTNET_SINCE), "explicit": False, "error": str(v)[:60] if v else None}
    ms = ms // 1000 * 1000
    return {"since": _iso(ms), "ms": ms, "explicit": True, "error": None}


def track_since(testnet: bool) -> Optional[str]:
    return track_reset(testnet)["since"]


def track_marks(testnet: bool) -> Dict[str, tuple]:
    """The positions the account held when the owner reset the count, each with its mark then: {coin: (signed qty, mark)}. From the
    reset on, a position held across it is counted as if opened at that mark, so P&L, win rate and P&L by market start fresh. None
    when the reset time itself cannot be read: the count then starts at the built-in date, and the prices of another moment are wrong."""
    if not testnet or not track_reset(testnet)["explicit"]:
        return {}
    out = {}
    for c, v in (_jload_cached(D.APP / "desk.json").get("testnet_baseline_positions") or {}).items():
        try:
            q, m = float(v[0]), float(v[1])
            if math.isfinite(q) and math.isfinite(m) and q and m > 0:       # a 1e999 in a hand-edited file is inf: not a baseline
                out[c] = (q, m)
        except (TypeError, ValueError, IndexError):
            continue
    return out


def track_base(testnet: bool) -> Optional[float]:
    """The account's equity at the tracking start, when the owner reset the count at a known balance (state/app/desk.json).
    With it, P&L since the reset is simply equity now less that balance less anything paid in since: the number the exchange shows.
    None when the reset time cannot be read (2026-11-18 review): the count then starts at the built-in date, and the balance of the
    owner's reset less the money moved since the built-in date counted a deposit twice. No figure is better than a wrong one."""
    if not testnet or not track_reset(testnet)["explicit"]:
        return None
    return D.fnum(_jload_cached(D.APP / "desk.json").get("testnet_baseline_equity"))


def is_spot(coin) -> bool:
    """Hyperliquid names spot pairs '@107' or 'HYPE/USDC'; perps are plain tickers ('ETH', 'xyz:SP500')."""
    c = str(coin or "")
    return c.startswith("@") or "/" in c


# ------------------------------------------------------------------------------------------------ files
def _read_state(p: Path) -> tuple:
    """A JSON state file read strictly: (the dict, None), or (None, why not): "missing", or "could not be read" for a file that is
    there but does not parse (half-written by a pass that is saving it). data.jload answers {} for both, which is right for a page that
    shows a missing file as missing but wrong for a figure: an empty spot leg is a leg of zero, an unreadable one is unknown."""
    try:
        raw = Path(p).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError as e:
        return None, f"could not be read ({type(e).__name__})"
    try:
        d = json.loads(raw)
    except ValueError:
        return None, "could not be read (cut short or not JSON)"
    return (d, None) if isinstance(d, dict) else (None, "could not be read (not an object)")


# Read-side caches keyed on a file's (mtime_ns, size, inode) (Wave 41-D). Read only: nothing here writes, sends or arms anything.
# desk.json is read by every part of a desk build (the reset time, the baseline marks, the baseline equity, the gear, each
# separately), and testnet_slippage() globbed, stat-ed, merged and sorted every runner's journal on each /api/desk. A cached entry
# is trusted only once the file has been quiet for _STATE_SETTLE_NS: a rewrite of the same size inside the file system's timestamp
# granularity (the "racy timestamp" case) would otherwise read as unchanged, so a file touched in the last two seconds is always
# read again. A different path (the tests move D.APP / D.EXEC) is a different key.
_STATE_SETTLE_NS = 2_000_000_000
_STATE_CACHE_MAX = 64
_STATE_TEXT: Dict[str, tuple] = {}        # path -> ((mtime_ns, size, inode), text)
_STATE_LOCK = threading.Lock()
_SLIP_MEMO: Dict[tuple, dict] = {}        # (since_ms, ((journal path, signature), ...)) -> testnet_slippage's answer


def _file_sig(st) -> tuple:
    return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))


def _settled(st) -> bool:
    return time.time_ns() - st.st_mtime_ns >= _STATE_SETTLE_NS


def _jload_cached(p: Path):
    """data.jload's answer (the dict or list in the file, {} when it is missing or not JSON), without opening the file again while
    it is unchanged. The text is what is kept, so every call parses its own object and nothing is shared between callers."""
    p = Path(p)
    try:
        st = p.stat()
    except OSError:
        return {}
    sig = _file_sig(st)
    with _STATE_LOCK:
        hit = _STATE_TEXT.get(str(p))
    if hit is not None and hit[0] == sig:
        text = hit[1]
    else:
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return {}
        try:
            st2 = p.stat()
        except OSError:
            st2 = None
        if st2 is not None and _file_sig(st2) == sig and _settled(st2):
            with _STATE_LOCK:
                if len(_STATE_TEXT) >= _STATE_CACHE_MAX and str(p) not in _STATE_TEXT:
                    _STATE_TEXT.pop(next(iter(_STATE_TEXT)))
                _STATE_TEXT[str(p)] = (sig, text)
    try:
        d = json.loads(text)
    except ValueError:
        return {}
    return d if isinstance(d, (dict, list)) else {}


def _tmp_beside(p: Path) -> Path:
    """A temporary file's name beside p that no other writer shares: the process, the thread and a random part (two threads of the
    app writing the same file used to share one name by process id alone)."""
    return p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")


def _replace_bytes(p: Path, body: bytes) -> None:
    """Write body to a temporary file beside p, then rename it over p (retried while Windows holds p open); no temporary file is left."""
    tmp = _tmp_beside(p)
    try:
        tmp.write_bytes(body)
        replace_retry(tmp, p)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _write_atomic(p: Path, text: str) -> None:
    """Write a whole file or nothing: a temporary file beside it, then a rename over it (atomic on Windows and Linux)."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    _replace_bytes(p, text.encode("utf-8"))


READ_SINCE_MAX = 64 * 1024 * 1024        # the most read from a log for one period; past it the reader says it was cut (truncated)
_SINCE: Dict[tuple, dict] = {}           # (path, since_ms, raw, fields) -> {"end": byte offset read to, "rows": parsed, "size", "ino"}


def _line_ms(line: bytes, t_of) -> Optional[int]:
    try:
        return t_of(json.loads(line))
    except Exception:
        return None


def _read_since(p: Path, since_ms: int, t_of, max_bytes: int = READ_SINCE_MAX, raw: bool = False, fields: Optional[tuple] = None) -> List:
    """Every JSON line of an append-only log written in time order whose time (t_of(record) in ms) is at or after since_ms, however far
    back that is: the start is found by bisecting the file's bytes on the line times, then the rest is read forward. A data.tail_lines
    read stops at 2 MB, which is two to three days of the shadow's fills, so fills since an older reset fell off the start (2026-11-18
    review). Kept between calls and extended by what was appended since. raw: t_of takes the line's bytes instead of its JSON. Lines
    that do not parse are skipped. When more than max_bytes lie after the start, only the last max_bytes are read and the answer's
    `truncated` attribute is True. fields: only these keys of each record are kept (and handed back), so a log of large records (a
    runner's journal) does not stay in memory whole between calls."""
    p = Path(p)
    tf = t_of if raw else (lambda b: _line_ms(b, t_of))
    try:
        st = p.stat()
    except OSError:
        return _Rows()
    key = (str(p), int(since_ms), raw, tuple(fields) if fields else None)
    kept = _SINCE.get(key)
    if kept and kept["size"] <= st.st_size and kept["ino"] == getattr(st, "st_ino", 0) and kept["mt"] <= st.st_mtime:
        start, rows, trunc = kept["end"], list(kept["rows"]), kept["truncated"]
    else:
        start, rows, trunc = None, [], False
    try:
        with open(p, "rb") as f:
            if start is None:
                lo, hi = 0, st.st_size                        # the first line start at or after which every line is >= since_ms
                while hi - lo > 4096:
                    mid = (lo + hi) // 2
                    f.seek(mid)
                    f.readline()                              # to the start of the next whole line
                    t = None
                    while t is None:
                        ln = f.readline()
                        if not ln:
                            break
                        t = tf(ln.strip()) if ln.strip() else None
                    if t is None or t >= since_ms:
                        hi = mid
                    else:
                        lo = mid
                start = lo
                if st.st_size - start > max_bytes:
                    start, trunc = st.st_size - max_bytes, True
                f.seek(start)
                if start:
                    f.readline()                              # a cut line: the next whole one is the first read
                    start = f.tell()
            else:
                f.seek(start)
            for ln in f:
                if not ln.endswith(b"\n"):                       # a line still being written: read it next time
                    break
                start = f.tell()
                b = ln.strip()
                if not b:
                    continue
                try:
                    rec = b if raw else json.loads(b)
                    t = t_of(rec)
                except Exception:
                    continue
                if t is not None and t >= since_ms:
                    rows.append({k: rec[k] for k in fields if k in rec} if (fields and isinstance(rec, dict)) else rec)
            end = start
    except OSError:
        return _Rows()
    if len(_SINCE) >= 32 and key not in _SINCE:                 # a handful of logs and periods are read; never let the memory grow
        _SINCE.pop(next(iter(_SINCE)))
    _SINCE[key] = {"end": end, "rows": rows, "size": st.st_size, "ino": getattr(st, "st_ino", 0), "mt": st.st_mtime, "truncated": trunc}
    out = _Rows(rows)
    out.truncated = trunc
    return out


class _Rows(list):
    truncated = False


# The account's equity, read from the exchange about once a minute while the app runs. The exchange's own history is too coarse for a
# period that began an hour ago (about one point an hour, with gaps), so the desk's P&L curve is drawn from these readings as well.
# Bounded: when the file passes EQ_LOG_MAX_BYTES it is rewritten with every reading of the last EQ_LOG_KEEP_MS (or since the reset, when
# that is more recent) and one reading an hour per account from before then back to the reset, so it never grows without end however old
# the reset is (2026-11-18 review: with a reset older than EQ_LOG_KEEP_MS everything since it was kept, and the rewrite ran on every line
# once the file passed the cap) and never loses the shape of the curve the desk draws.
EQ_LOG = "equity_log.jsonl"
EQ_LOG_MAX_BYTES = 24 * 1024 * 1024
EQ_LOG_KEEP_MS = 14 * 86_400_000
EQ_LOG_THIN_MS = 3_600_000             # before the full-resolution stretch: one reading per account per hour
_EQ: Dict[str, list] = {}


def _eq_from() -> int:
    """The oldest reading kept and read: the reset, or EQ_LOG_KEEP_MS ago when that is earlier."""
    now = int(time.time() * 1000)
    reset = int(track_reset(True)["ms"] or 0)
    return max(0, min(reset or now, now - EQ_LOG_KEEP_MS))


def _eq_full_from() -> int:
    """Readings from here on are kept at full resolution: the reset, or EQ_LOG_KEEP_MS ago when the reset is older than that."""
    now = int(time.time() * 1000)
    reset = int(track_reset(True)["ms"] or 0)
    return max(0, reset, now - EQ_LOG_KEEP_MS)


def _eq_keep(rows, t_of, k_of, keep_from: int, full_from: int) -> list:
    """rows (in time order) that compaction keeps: none before keep_from, all from full_from on, the first of each hour per account between."""
    out, seen = [], set()
    for r in rows:
        t = t_of(r)
        if t is None or t < keep_from:
            continue
        if t < full_from:
            b = (k_of(r), t // EQ_LOG_THIN_MS)
            if b in seen:
                continue
            seen.add(b)
        out.append(r)
    return out


def equity_log(key: str) -> List[list]:
    if key not in _EQ:
        rows = []
        for j in _read_since(D.APP / EQ_LOG, _eq_from(), lambda j: int(j["t"]), fields=("k", "t", "eq")):
            try:
                if j.get("k") == key:
                    rows.append([int(j["t"]), float(j["eq"])])
            except Exception:
                continue
        _EQ[key] = sorted(rows)
    return _EQ[key]


def _eq_compact(p: Path) -> None:
    """Rewrite the equity log, atomically: every line from _eq_full_from() on, one an hour per account from _eq_from() to then."""
    keep_from, full_from = _eq_from(), _eq_full_from()
    tk = lambda b: _line_ms(b, lambda j: int(j["t"]))

    def key_of(b):
        try:
            return json.loads(b).get("k")
        except Exception:
            return None
    try:
        with open(p, "rb") as f:
            lines = _eq_keep((ln.strip() for ln in f if ln.strip()), tk, key_of, keep_from, full_from)
        # each line stripped and ended with one "\n", written in binary: on Windows a text-mode rewrite of "\r\n" lines doubled the "\r"
        # and the log then read as blank lines (found by the suite on the owner's PC, 2026-11-18)
        _replace_bytes(p, b"".join(ln + b"\n" for ln in lines))
        _SINCE.clear()
        _EQ.clear()                                      # read again from the rewritten file: the readings in memory are thinned the same way
    except OSError:
        pass


def log_equity(key: str, t_ms: int, eq: Optional[float], every_ms: int = 60_000, allow_zero: bool = False) -> None:
    """allow_zero: the figure may rightly be 0 (a P&L); an account's equity never is, and a 0 there is a read that failed."""
    if eq is None or (not eq and not allow_zero):
        return
    rows = equity_log(key)
    if rows and t_ms - rows[-1][0] < every_ms:
        return
    rows.append([t_ms, float(eq)])
    if len(rows) % 1440 == 0:                            # about once a day: the readings in memory are bounded as the file is
        rows[:] = _eq_keep(rows, lambda r: r[0], lambda r: key, _eq_from(), _eq_full_from())
    p = D.APP / EQ_LOG
    try:
        with open(p, "a", encoding="utf-8", newline="\n") as f:      # one line ending on every platform
            f.write(json.dumps({"k": key, "t": t_ms, "eq": round(float(eq), 6)}) + "\n")
        if p.stat().st_size > EQ_LOG_MAX_BYTES:
            _eq_compact(p)
    except OSError:
        pass


# ------------------------------------------------------------------------------------------------ shared arithmetic
def stats(closed: List[dict]) -> dict:
    pnl = [c["pnl"] for c in closed]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    gw, gl = sum(wins), -sum(losses)
    return {"closed": len(pnl), "wins": len(wins), "losses": len(losses),
            "win_rate": (len(wins) / len(pnl)) if pnl else None, "realized": sum(pnl),
            "avg_win": (gw / len(wins)) if wins else None, "avg_loss": (-gl / len(losses)) if losses else None,
            "profit_factor": (gw / gl) if gl > 0 else (None if not wins else float("inf")),
            "best": max(pnl) if pnl else None, "worst": min(pnl) if pnl else None}


class Ledger:
    """Average-cost position keeping, one coin at a time; emits a closed position each time one returns to zero or flips."""

    def __init__(self, book: str):
        self.book, self.pos, self.closed = book, {}, []

    def fill(self, t: str, coin: str, side: int, qty: float, px: float) -> None:
        if qty <= 0 or px <= 0:
            return
        p = self.pos.get(coin)
        signed = side * qty
        if p is None or abs(p["q"]) * px < EPS_USD:
            self.pos[coin] = {"q": signed, "avg": px, "opened": t, "realized": 0.0, "peak": abs(signed), "exit_n": 0.0, "exit_q": 0.0}
            return
        if (p["q"] > 0) == (signed > 0):                      # adding
            nq = p["q"] + signed
            p["avg"] = (abs(p["q"]) * p["avg"] + qty * px) / abs(nq)
            p["q"] = nq
            p["peak"] = max(p["peak"], abs(nq))
            return
        close = min(qty, abs(p["q"]))                         # reducing
        sgn = 1 if p["q"] > 0 else -1
        p["realized"] += close * (px - p["avg"]) * sgn
        p["exit_n"] += close * px
        p["exit_q"] += close
        p["q"] -= sgn * close
        rest = qty - close
        if abs(p["q"]) * px < EPS_USD:
            notional = p["peak"] * p["avg"]
            self.closed.append({"book": self.book, "coin": coin, "side": "long" if sgn > 0 else "short", "opened": p["opened"], "closed": t,
                                "qty": p["peak"], "entry": p["avg"], "exit": p["exit_n"] / p["exit_q"] if p["exit_q"] else px,
                                "pnl": p["realized"], "ret": (p["realized"] / notional) if notional else None, "notional": notional})
            del self.pos[coin]
            if rest > 0:
                self.fill(t, coin, side, rest, px)

    def open_positions(self, marks: Dict[str, float]) -> List[dict]:
        out = []
        for c, p in self.pos.items():
            m = marks.get(c)
            out.append({"book": self.book, "coin": c, "side": "long" if p["q"] > 0 else "short", "qty": abs(p["q"]), "entry": p["avg"], "mark": m,
                        "value": abs(p["q"]) * (m or p["avg"]), "upnl": (p["q"] * (m - p["avg"])) if m else None, "opened": p["opened"]})
        return out


# ------------------------------------------------------------------------------------------------ paper books
def paper_book(name: str) -> dict:
    """One paper book's positions and closed trades, rebuilt from its journal. Cached until the journal changes."""
    d = D.runner_dir(name)
    jp = d / "journal.jsonl"

    def build():
        led, trades = Ledger(name), []
        try:
            with open(jp, encoding="utf-8") as f:
                for line in f:
                    try:
                        j = json.loads(line)
                    except ValueError:
                        continue
                    t = j.get("ran") or j.get("as_of")
                    for o, fl in zip(j.get("orders") or [], j.get("fills") or []):
                        if not fl.get("ok"):
                            continue
                        q, px = D.fnum(fl.get("filled_qty"), 0.0), D.fnum(fl.get("avg_px")) or D.fnum(o.get("mid"))
                        if not q or not px:
                            continue
                        led.fill(t, o["coin"], int(o["side"]), q, px)
                        trades.append({"t": t, "book": name, "coin": o["coin"], "side": "buy" if int(o["side"]) > 0 else "sell", "qty": q, "px": px,
                                       "usd": q * px, "reduce": bool(o.get("reduce_only"))})
        except OSError:
            pass
        venue = D.jload(d / "paper_venue.json")
        marks = {k: D.fnum(v) for k, v in (venue.get("px") or {}).items() if D.fnum(v)}
        opens = led.open_positions(marks)
        spot = D.jload(d / "paper_spot.json")                 # the HYPE hedge's spot leg: it offsets the short perp, so it belongs beside it
        sq, cash = D.fnum(spot.get("qty"), 0.0), D.fnum(spot.get("cash"), 0.0)
        if sq and sq * (marks.get("HYPE") or 0) >= EPS_USD:
            entry = -cash / sq if cash else None
            m = marks.get("HYPE")
            opens.append({"book": name, "coin": "HYPE spot", "side": "long", "qty": sq, "entry": entry, "mark": m, "value": sq * m,
                          "upnl": (sq * (m - entry)) if (m and entry) else None, "opened": None})
        return {"book": name, "open": opens, "closed": led.closed, "trades": trades[-200:], "stats": stats(led.closed),
                "upnl": sum(p["upnl"] or 0 for p in opens), "exposure": sum(p["value"] for p in opens), "equity": D.fnum(venue.get("equity"))}
    return D.CACHE.get(f"desk:{name}", 60, build, watch=[jp])


# ------------------------------------------------------------------------------------------------ the live accounts
def _info(body: dict, testnet: bool = True, timeout: float = 12):
    import urllib.request
    url = "https://api.hyperliquid-testnet.xyz/info" if testnet else "https://api.hyperliquid.xyz/info"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


_KEPT: Dict[tuple, dict] = {}          # (kind, network, address) -> {"rows": [...], "seen": set of keys}: what was already read
_OVERLAP_MS = 3_600_000               # re-read the last hour each time, so a record that arrived late is still picked up


def _net(testnet: Optional[bool]) -> str:
    if testnet is None:
        raise ValueError("say which network the records are from (testnet=True or False): one address has a history on each")
    return "tn" if testnet else "mn"


def _paged(info, kind: str, addr: str, page: int, key, keep: bool = False, testnet: Optional[bool] = None) -> List[dict]:
    """Every record since the account began, a page at a time (fills come 2,000 to a page, funding 500).
    keep: remember what was read and fetch only from an hour before the newest record next time. The full history took over a
    minute to page through on the testnet account (thousands of hourly funding payments), so every refresh made the desk wait.
    testnet: which network the records come from, required with keep. What is kept is the network's own (2026-11-18 lane F audit: kept
    by kind and address only, the mainnet desk showed the testnet's fills, fees, funding and faucet deposits, since one address usually
    has an account on both; the testnet faucet asks for a mainnet deposit from the same address)."""
    ck = (kind, _net(testnet), addr) if keep else None
    kept = (_KEPT.get(ck) or _kept_load(kind, addr, key, testnet)) if keep else None
    if kept and kept["rows"]:
        start = max(0, max(int(r.get("time") or 0) for r in kept["rows"]) - _OVERLAP_MS)
        out, seen = list(kept["rows"]), set(kept["seen"])
        for _ in range(40):
            batch = info({"type": kind, "user": addr, "startTime": start}) or []
            fresh = [b for b in batch if key(b) not in seen]
            for b in fresh:
                seen.add(key(b))
            out += fresh
            if len(batch) < page or not batch:
                break
            nxt = max(int(b.get("time") or 0) for b in batch)
            if nxt <= start:
                break
            start = nxt
        if len(out) != len(kept["rows"]) or ck not in _KEPT:
            _kept_save(kind, addr, out, testnet)
        _KEPT[ck] = {"rows": out, "seen": seen}
        return out
    out, seen, start = [], set(), 0
    for _ in range(40):
        batch = info({"type": kind, "user": addr, "startTime": start}) or []
        fresh = [b for b in batch if key(b) not in seen]
        for b in fresh:
            seen.add(key(b))
        out += fresh
        if len(batch) < page or not fresh:
            break
        start = max(int(b.get("time") or 0) for b in batch)
    if keep:
        _KEPT[ck] = {"rows": out, "seen": seen}
        _kept_save(kind, addr, out, testnet)
    return out


def _kept_path(kind: str, addr: str, testnet: Optional[bool] = None) -> Path:
    """state/app/cache/<kind>_<tn|mn>_<last 8 of the address>.json. See _kept_migrate for the files named before the network was."""
    return D.APP / "cache" / f"{kind}_{_net(testnet)}_{addr[-8:].lower()}.json"


def _kept_migrate(kind: str, addr: str) -> None:
    """A file named without the network (<kind>_<last 8>.json, before 2026-11-18) gets its network's name: the mainnet's when the
    address is the mainnet account's, otherwise the testnet's (the testnet desk wrote it). When the testnet and mainnet addresses share
    those last 8 characters, both desks wrote the one file, its records cannot be told apart, and it is deleted instead: the cost is one
    full read of the history, 15-20 s on the first desk after the update."""
    old = D.APP / "cache" / f"{kind}_{addr[-8:].lower()}.json"
    if not old.exists():
        return
    tail = lambda a: (a or "")[-8:].lower()
    tn_a, mn_a = tail(D.testnet_address()), tail(mainnet_address())
    try:
        if tn_a and mn_a and tn_a == mn_a:
            old.unlink()
            return
        new = _kept_path(kind, addr, testnet=not (mn_a and tail(addr) == mn_a))
        if new.exists():
            old.unlink()
        else:
            replace_retry(old, new)
    except OSError:
        pass


def _kept_load(kind: str, addr: str, key, testnet: Optional[bool] = None) -> Optional[dict]:
    """What was read before the app last stopped: the first desk after a restart took 15-20 s to page the whole history again."""
    _kept_migrate(kind, addr)
    try:
        rows = json.loads(_kept_path(kind, addr, testnet).read_text(encoding="utf-8"))
        return {"rows": rows, "seen": {key(r) for r in rows}} if isinstance(rows, list) and rows else None
    except (OSError, ValueError, TypeError):
        return None


def _kept_save(kind: str, addr: str, rows: List[dict], testnet: Optional[bool] = None) -> None:
    try:
        p = _kept_path(kind, addr, testnet)
        p.parent.mkdir(parents=True, exist_ok=True)
        _replace_bytes(p, json.dumps(rows).encode("utf-8"))
    except OSError:
        pass


def _f(v, d=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def episodes(fills: List[dict], book: str, funding: Optional[List[dict]] = None, rebase: Optional[Dict[str, tuple]] = None,
             rebase_ms: int = 0, unmarked=()) -> dict:
    """Positions from the exchange's own fills. Each fill states the position before it (startPosition), so a position is
    followed exactly from the fill that opens it to the fill that brings it back to zero, however many fills that takes.
    Its P&L is the exchange's closed P&L on those fills, less every fee paid on them, opening fees included, plus the funding it
    was paid while it was open: a carry position earns its keep in funding, not in price.
    rebase ({coin: (signed qty, mark)}) with rebase_ms: count from a reset instead. Only what happened from rebase_ms on is read; each
    position held then starts there as if opened at its mark, and every closing P&L is figured on average cost from those entries
    (the exchange's closed P&L is figured from the original entry, so it would carry gains and losses from before the reset).
    unmarked: coins held at the reset whose price then was not saved ({coin: signed qty then}, or just the names). They are left out of the rebase: every fill of theirs counts the
    exchange's own closed P&L, from the original entry, and their open position keeps the exchange's entry (avg None here). Counting them
    from their first fill after the reset instead made a close at that fill's price realize nothing (2026-11-18 review).
    Also returns "realized": one row per fill {t (ms), coin, gross, fee, reducing, fill}."""
    eps, closed, tiny = {}, [], 1e-9
    rows = []                                                # one per fill: what it realized, when, and its fee (see the return)
    fresh = rebase is not None
    held = dict(unmarked) if isinstance(unmarked, dict) else {c: None for c in unmarked or ()}
    unmarked = set(held) - set(rebase or {})
    if fresh:
        t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rebase_ms / 1000))
        for c, (q, m) in rebase.items():
            eps[c] = {"book": book, "coin": c, "side": "long" if q > 0 else "short", "opened": t0, "in_n": abs(q) * m, "in_q": abs(q),
                      "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": 0.0, "funding": 0.0, "carried": True, "avg": m}
        for c in unmarked:                                   # open from the reset, so funding paid before its first fill is its own
            if held.get(c):
                eps[c] = {"book": book, "coin": c, "side": "long" if held[c] > 0 else "short", "opened": t0, "in_n": 0.0, "in_q": 0.0,
                          "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": 0.0, "funding": 0.0, "carried": True, "avg": None, "exchange": True}
        fills = [x for x in fills if int(x.get("time") or 0) >= rebase_ms]
        funding = [x for x in (funding or []) if int(x.get("time") or 0) >= rebase_ms]
    rank = fill_order(fills)                                 # the exchange's own sequence within one order's pieces, not tid order
    events = [(int(x.get("time") or 0), 0, "f", x) for x in fills] + [(int(x.get("time") or 0), 1, "u", x) for x in (funding or [])]
    for ts, _, kind, f in sorted(events, key=lambda e: (e[0], e[1], rank.get(id(e[3]), 0) if e[2] == "f" else 0)):
        if kind == "u":                                     # a funding payment goes to the position open in that coin
            dl = f.get("delta") or {}
            e = eps.get(dl.get("coin"))
            if e is not None:
                e["funding"] += _f(dl.get("usdc"))
            continue
        coin, sz, px, fee = f.get("coin"), _f(f.get("sz")), _f(f.get("px")), _f(f.get("fee"))
        sgn = 1 if f.get("side") == "B" else -1
        sp = _f(f.get("startPosition"))
        end = sp + sgn * sz
        t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(f.get("time") or 0) / 1000))
        e = eps.get(coin)
        if e is None or abs(sp) <= tiny:
            held_before = fresh and coin in unmarked and abs(sp) > tiny        # opened before the reset at a price this does not have
            e = eps[coin] = {"book": book, "coin": coin, "side": "long" if (end if abs(end) > tiny else sgn) > 0 else "short", "opened": t,
                             "in_n": 0.0, "in_q": 0.0, "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": 0.0, "funding": 0.0, "carried": abs(sp) > tiny,
                             "avg": None if held_before else px, "exchange": held_before}
        own = not fresh or e.get("exchange")                                   # this position counts the exchange's own closed P&L
        adding = abs(end) > abs(sp) + tiny and (sp == 0 or (sp > 0) == (end > 0))
        if adding:
            if e.get("avg") is not None:
                e["avg"] = (abs(sp) * e["avg"] + sz * px) / abs(end) if abs(end) > tiny else px
            e["in_n"] += sz * px
            e["in_q"] += sz
            e["fees"] += fee
            rows.append({"t": ts, "coin": coin, "gross": _f(f.get("closedPnl")) if own else 0.0, "fee": fee, "reducing": False, "fill": f})
            continue
        part = min(sz, abs(sp)) if abs(sp) > tiny else sz
        share = part / sz if sz else 1.0
        e["out_n"] += part * px
        e["out_q"] += part
        got = _f(f.get("closedPnl")) if own else part * (px - (e["avg"] if e.get("avg") is not None else px)) * (1 if sp > 0 else -1)
        e["pnl"] += got
        e["fees"] += fee * share
        rows.append({"t": ts, "coin": coin, "gross": got, "fee": fee, "reducing": True, "fill": f})
        if abs(end) <= tiny or (end > 0) != (sp > 0):
            net = e["pnl"] - e["fees"] + e["funding"]
            closed.append({"book": book, "coin": coin, "side": e["side"], "opened": e["opened"], "closed": t, "closed_ms": ts, "qty": e["in_q"] or e["out_q"],
                           "entry": (e["in_n"] / e["in_q"]) if e["in_q"] else None, "exit": (e["out_n"] / e["out_q"]) if e["out_q"] else None,
                           "gross": e["pnl"], "fees": e["fees"], "funding": e["funding"], "pnl": net, "notional": e["in_n"] or e["out_n"],
                           "ret": (net / e["in_n"]) if e["in_n"] else None, "carried_in": e["carried"]})
            del eps[coin]
            rest = sz - part
            if abs(end) > tiny and rest > tiny:                 # a flip: the rest opens the other side
                eps[coin] = {"book": book, "coin": coin, "side": "long" if end > 0 else "short", "opened": t, "in_n": rest * px, "in_q": rest,
                             "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": fee * (1 - share), "funding": 0.0, "carried": False, "avg": px}
    # realized: every fill in time order with the P&L it realized (a partial close of a position still open included), counted the
    # same way as the closed positions above, so a period's realized P&L is the sum of the fills inside it.
    return {"closed": closed, "open_episodes": eps, "realized": rows}


DOLLARS = ("USDC", "USDT", "USDH")
_TRANSFERS: Dict[tuple, tuple] = {}    # (address, testnet) -> (read at ms, the ledger as then read), for a refresh on which that read fails
TRANSFERS_STALE_MS = 600_000           # a list read longer ago than this does not stand in for a failed read: money moved since is unknown


def external_flow(dl: dict, addr: str, testnet: bool) -> Optional[float]:
    """What one ledger entry (userNonFundingLedgerUpdates) added to the account's equity from outside (+) or took out of it (-), in
    dollars. 0.0: money that stayed inside the account, such as a move between its own spot and perp sides (equity counts both sides,
    unified or not). None: a kind this cannot place; the caller then does not claim an exact P&L."""
    kind, me = str(dl.get("type") or ""), addr.lower()
    usdc = abs(_f(dl.get("usdc")))
    user, dest = str(dl.get("user") or "").lower(), str(dl.get("destination") or "").lower()
    if kind in ("accountClassTransfer", "liquidation"):
        return 0.0
    if kind == "deposit":
        return usdc
    if kind == "withdraw":
        return -usdc
    if kind in ("internalTransfer", "subAccountTransfer", "spotTransfer", "send"):
        if kind in ("spotTransfer", "send"):
            tok = str(dl.get("token") or "").split(":")[0]
            if testnet and tok not in DOLLARS:              # the testnet's equity counts dollar balances only (faucet tokens are left out)
                return 0.0
            usdc = abs(_f(dl.get("usdcValue"), _f(dl.get("amount")) if tok in DOLLARS else float("nan")))
            if usdc != usdc:
                return None
        if user and user == dest:                           # between the account's own balances
            return 0.0
        if dest == me:
            return usdc
        if user == me:
            return -usdc
        return None
    if kind in ("vaultDeposit", "vaultCreate"):             # a vault's balance is not in the account's equity
        return -usdc
    if kind == "vaultWithdraw":
        got = _f(dl.get("netWithdrawnUsd"), _f(dl.get("usdc"), float("nan")))
        return None if got != got else abs(got)
    if kind == "cStakingTransfer" and testnet:              # staking moves HYPE, which the testnet's equity leaves out
        return 0.0
    return None


def _conversion_dollars(f: dict) -> float:
    """The dollars a spot conversion on the testnet put into the account's equity (a sale of faucet tokens) or took out (a purchase).
    The testnet's equity counts dollar balances only, so a sale's proceeds arrive like a deposit: they are not P&L."""
    n, fee, tok = _f(f.get("sz")) * _f(f.get("px")), _f(f.get("fee")), f.get("feeToken")
    if f.get("side") == "A":
        return n - (fee if (tok is None or tok in DOLLARS) else 0.0)
    return -(n + (fee if tok in DOLLARS else 0.0))


def fill_order(fills: List[dict]) -> Dict[int, int]:
    """{id(fill): rank}: the order the exchange applied the fills in. One order that meets several resting orders gives several fills with
    the same time, and their trade ids (tid) are not in sequence, so sorting by (time, tid) could put a later piece first: its
    startPosition then said a position opened after the owner's reset was already held at it, and 44 such positions were counted from the
    wrong start (2026-11-18, on the owner's account). Within one coin and one time the pieces are chained instead: each piece's
    startPosition is where the one before it ended."""
    groups: Dict[tuple, List[dict]] = {}
    for f in fills:
        groups.setdefault((f.get("coin"), int(f.get("time") or 0)), []).append(f)
    rank: Dict[int, int] = {}
    n = 0
    for key in sorted(groups, key=lambda k: k[1]):
        g = groups[key]
        if len(g) > 1:
            def end(x):
                return _f(x.get("startPosition")) + (1 if x.get("side") == "B" else -1) * _f(x.get("sz"))
            left, chain = list(g), []
            ends = [end(x) for x in g]
            tol = 1e-9 + 1e-9 * max(abs(_f(x.get("startPosition"))) for x in g)
            heads = [x for x in g if not any(abs(_f(x.get("startPosition")) - e) <= max(tol, 1e-6 * abs(e)) for y, e in zip(g, ends) if y is not x)]
            cur = heads[0] if len(heads) == 1 else min(g, key=lambda x: int(x.get("tid") or 0))
            while cur is not None:
                chain.append(cur)
                left.remove(cur)
                e = end(cur)
                nxt = [x for x in left if abs(_f(x.get("startPosition")) - e) <= max(tol, 1e-6 * abs(e))]
                cur = nxt[0] if nxt else (min(left, key=lambda x: int(x.get("tid") or 0)) if left else None)
            g = chain
        for f in g:
            rank[id(f)] = n
            n += 1
    return rank


def positions_at(fills: List[dict], t_ms: int) -> Dict[str, float]:
    """The perp positions the account held at t_ms, from its fills: each fill states the position before it, so the last fill before
    t_ms gives what was left, and the first one after it what was there. {coin: signed qty}, flat coins left out."""
    before, after, tiny = {}, {}, 1e-9
    rank = fill_order(fills)
    for f in sorted(fills, key=lambda x: rank[id(x)]):
        c, t = f.get("coin"), int(f.get("time") or 0)
        if is_spot(c):
            continue
        sp = _f(f.get("startPosition"))
        if t < t_ms:
            before[c] = sp + (1 if f.get("side") == "B" else -1) * _f(f.get("sz"))
        elif c not in after:
            after[c] = sp
    out = dict(before)
    out.update(after)                                       # the fill after says it outright
    return {c: q for c, q in out.items() if abs(q) > tiny}


def account_state(addr: str, testnet: bool, info) -> dict:
    """Perp positions and margin, plus spot balances: on mainnet every spot balance valued at mid (the HYPE hedge holds spot there, and
    spot is not in the perp account value); on testnet only dollar balances, because its spot wallet also holds faucet HYPE and test tokens
    the system never traded. Dollars sitting on the spot side are still the account's money."""
    # The positions (with their open P&L) and the dollar balances (which hold that P&L in a unified account) are separate requests. Read
    # one after the other they straddled price moves, and the desk's "other" (equity less closed, fees, funding and open) moved by $11
    # between two refreshes (2026-11-18). Sent together, they describe one moment as closely as the exchange allows.
    asks = [{"type": "clearinghouseState", "user": addr}, {"type": "spotClearinghouseState", "user": addr}, {"type": "userAbstraction", "user": addr}]
    with ThreadPoolExecutor(max_workers=3) as pool:
        sent = [pool.submit(info, a) for a in asks]

    def info(body, _plain=info):                             # the answers sent together, each read in the order the code below asks
        for a, f in zip(asks, sent):
            if a == body:
                return f.result()
        return _plain(body)
    ch = info({"type": "clearinghouseState", "user": addr}) or {}
    ms = ch.get("marginSummary") or {}
    pos = []
    for ap in ch.get("assetPositions") or []:
        p = ap.get("position") or {}
        q = _f(p.get("szi"))
        if not q:
            continue
        val = _f(p.get("positionValue"))
        pos.append({"coin": p.get("coin"), "side": "long" if q > 0 else "short", "qty": abs(q), "entry": _f(p.get("entryPx"), None),
                    "mark": (val / abs(q)) if q else None, "value": val, "upnl": _f(p.get("unrealizedPnl")),
                    "funding": _f(((p.get("cumFunding") or {}).get("sinceOpen"))), "liq": _f(p.get("liquidationPx"), None),
                    "lev": (p.get("leverage") or {}).get("value"), "margin": _f(p.get("marginUsed"))})
    spot_val, spot, usd_total, usd_hold, sp = 0.0, [], 0.0, 0.0, {}
    failed = None                                           # a read that failed: the account's value cannot be stated without it
    try:
        from ..fund import nav as _nav
        sp = info({"type": "spotClearinghouseState", "user": addr}) or {}
        balances = sp.get("balances") or []
        usd_tot_d, usd_hold_d = _nav.spot_dollar_totals(balances, dollar_coins=_nav.ALL_DOLLAR_COINS)
        usd_total, usd_hold = float(usd_tot_d), float(usd_hold_d)
        mids = {} if testnet else (info({"type": "allMids"}) or {})
        for b in balances:
            tot = _f(b.get("total"))
            if not tot:
                continue
            coin = b.get("coin")
            if testnet and coin not in ("USDC", "USDT", "USDH"):   # testnet spot also holds faucet HYPE and test tokens the system never traded
                continue
            if coin in ("USDC", "USDT", "USDH"):
                px = 1.0
            else:
                px = _f(mids.get(coin), 0.0)
                if coin == _nav.HEDGE_COIN and px <= 0.0:
                    raise ValueError(f"missing {coin} mid price to value spot holding ({tot})")
            v = tot * px
            if v < 1.0:                                     # dust and unpriced tokens
                continue
            spot_val += v
            if coin not in DOLLARS:                         # dollar balances (USDC, USDT, USDH) are the account's money, never a position
                entry_n = _f(b.get("entryNtl"), 0.0)
                spot.append({"coin": f"{coin} spot", "side": "long", "qty": tot, "entry": (entry_n / tot) if tot and entry_n else None, "mark": px or None,
                             "value": v, "upnl": (v - entry_n) if entry_n else None, "funding": None})
    except Exception as e:
        failed = f"the spot balances could not be read ({type(e).__name__})"
    perp = _f(ms.get("accountValue"))
    try:                                                    # unified account: the perp collateral is inside the spot dollars, so never add the two
        mode = str(info({"type": "userAbstraction", "user": addr})).strip('"')
    except Exception as e:
        mode = ""
        failed = failed or f"the account mode could not be read ({type(e).__name__})"
    # Unified: the spot dollars ARE the account and the perp accountValue is a view of part of them, whichever is larger at the moment
    # (stack_testnet.account_value). Adding them when the perp side read higher counted the collateral twice (2026-11-18 review).
    unified = mode == "unifiedAccount"
    if unified and not failed and usd_total < perp - 1e-6:
        # the trading loop's own check (stack_testnet.account_value): the spot dollars hold the perp side, so fewer of them than the perp
        # value is a read that caught the two sides at different moments, not the account. The desk took it as equity and logged it.
        failed = f"unified account: spot dollars {usd_total:,.2f} below the perp value {perp:,.2f}, so the equity is not known from this read"
    # Without the spot balances a unified account would read as its perp side alone, and without the mode a unified account would
    # read as perp plus spot (2026-11-18 audit: both were logged and charted as the account's equity). No figure is better than that.
    eq = None if failed else (spot_val if unified else perp + spot_val)
    used = _f(ms.get("totalMarginUsed"))
    # What can still be put to work. Unified: the exchange holds the margin against the spot dollars, so free = dollars - hold.
    # Plain: the perp wallet's withdrawable. Either way it is the exchange's own figure, not equity minus margin worked out here.
    avail = None if failed else (max(0.0, usd_total - usd_hold) if unified else _f(ch.get("withdrawable"), None))
    return {"perp_value": perp, "spot_value": None if failed else spot_val, "equity": eq, "equity_ok": not failed, "error": failed,
            "mode": mode, "unified": unified,
            "positions": sorted(pos + spot, key=lambda r: -(r["value"] or 0)),
            "upnl": sum(p["upnl"] or 0 for p in pos + spot), "margin_used": used, "available": avail,
            "maintenance": _f(ch.get("crossMaintenanceMarginUsed"), None),
            "raw": {"mode": mode, "marginSummary": ms, "crossMarginSummary": ch.get("crossMarginSummary"), "withdrawable": ch.get("withdrawable"),
                    "crossMaintenanceMarginUsed": ch.get("crossMaintenanceMarginUsed"),
                    "spot_dollars": [b for b in sp.get("balances") or [] if b.get("coin") in ("USDC", "USDT", "USDH")],
                    "spot_keys": sorted(k for k in sp if k != "balances")}}


def pnl_curve(history: dict, prefix: str, since_ms: int, now_ms: int, equity: Optional[float], rebuilt: bool = False,
              readings: Optional[List[list]] = None, readings_from: int = 0) -> dict:
    """P&L since since_ms from the exchange's own history, starting at zero, and the account value along it.

    The exchange keeps a day, a week, a month and an all-time history, finer for the shorter ones. The finest one that reaches back to
    since_ms is used (a period that began an hour ago has no points in the weekly history, which is why today's P&L did not show).
    rebuilt: value = today's equity less the P&L made since each point, for accounts whose own value history cannot be used as it is
    (the testnet's perp-only history, a unified account, a deposit in the period)."""
    names = [prefix + n if not prefix else prefix + n[0].upper() + n[1:] for n in ("day", "week", "month", "allTime")]
    best = None
    for n in names:
        h = history.get(n) or {}
        pts = [p for p in h.get("pnl") or [] if h.get("from") is None or p[0] >= h["from"]]
        if len(pts) < 2:
            continue
        if readings and equity:
            # an equity reading as a point on this history: its last point is now, so P&L then = P&L now - (equity now - equity then).
            # Only readings taken since the last time money was paid in or out (readings_from), when equity moves with P&L alone.
            last = pts[-1][1]
            have = [p[0] for p in pts]
            add = [[t, last - (equity - e)] for t, e in readings
                   if readings_from <= t < pts[-1][0] and all(abs(t - x) > 45_000 for x in have[-40:])]
            pts = sorted(pts + add)
        best = (n, pts, h)
        if pts[0][0] <= since_ms + 900_000:                  # this history reaches back far enough
            break
    if not best:
        return {"pnl": [], "value": [], "total": None, "src": None}
    n, pts, h = best
    before = [p for p in pts if p[0] <= since_ms]
    after = [p for p in pts if p[0] > since_ms]
    if before and after:                                     # the level at since_ms, between the two points around it
        a, b = before[-1], after[0]
        base = a[1] + (b[1] - a[1]) * ((since_ms - a[0]) / (b[0] - a[0])) if b[0] > a[0] else a[1]
        out = [[since_ms, 0.0]] + [[t, v - base] for t, v in after]
    elif after:
        base = after[0][1]
        out = [[t, v - base] for t, v in after]
    else:                                                    # nothing after since_ms yet
        return {"pnl": [], "value": [], "total": None, "src": n}
    total = out[-1][1]
    if rebuilt and equity:
        value = [[t, equity - (total - v)] for t, v in out]
    else:
        vv = dict(h.get("value") or [])
        value = [[t, vv[t]] for t, _ in out if t in vv]
    return {"pnl": out, "value": value, "total": total, "src": n, "last": out[-1][0]}


DEPTH_BAND = 0.009        # the furthest an order that adds exposure may pay from the mid (stack_testnet.OPEN_SLIP_MAX)


def book_depth(coins: List[str], testnet: bool = True, band: float = DEPTH_BAND) -> Dict[str, dict]:
    """For each market: its spread and the dollars resting on each side within band of the mid, from the exchange's order book."""
    from concurrent.futures import ThreadPoolExecutor

    def one(c):
        try:
            bids, asks = _info({"type": "l2Book", "coin": c}, testnet, timeout=8)["levels"]
            if not bids or not asks:
                return c, {"error": "empty book"}
            bb, ba = float(bids[0]["px"]), float(asks[0]["px"])
            mid = (bb + ba) / 2
            usd = lambda side, d: sum(float(x["px"]) * float(x["sz"]) for x in side if (float(x["px"]) / mid - 1) * d <= band)
            return c, {"mid": mid, "spread_bp": (ba / bb - 1) * 1e4, "bid_usd": usd(bids, -1), "ask_usd": usd(asks, 1)}
        except Exception as e:
            return c, {"error": type(e).__name__}
    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one, list(coins)))


def size_limits(coins: List[str], testnet: bool = False) -> Dict[str, Optional[float]]:
    """For each market, the position value up to which its top leverage applies (the exchange refuses an order that would take a position
    past it until the leverage is lowered). None when the market has one tier, so no such limit. A market the answer lacks is left out."""
    meta = _info({"type": "meta"}, testnet, timeout=10)
    tables = {int(k): v for k, v in (meta.get("marginTables") or [])}
    out: Dict[str, Optional[float]] = {}
    want = set(coins)
    for u in meta.get("universe") or []:
        if u.get("name") not in want:
            continue
        tiers = sorted(float(t["lowerBound"]) for t in (tables.get(int(u.get("marginTableId", -1))) or {}).get("marginTiers") or [])
        out[u["name"]] = tiers[1] if len(tiers) > 1 else None
    return out


def liquidity() -> dict:
    """Each open position on the active account against what its market's book can take inside the band: how much of it could be
    closed in one order, and how much more could be added. Cached a minute."""
    def build():
        A = live_account()
        if not A.get("ok"):
            return {"ok": False, "error": A.get("error")}
        if A.get("open") is None:
            return {"ok": False, "error": "the open positions could not be read just now"}
        pos = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin"))]
        books = book_depth([p["coin"] for p in pos], True)
        gear = D.fnum(D.text(D.TESTNET / "gear.txt")) or 1.0
        rows = []
        for p in pos:
            b = books.get(p["coin"]) or {}
            long_ = p["side"] == "long"
            exit_usd, add_usd = (b.get("bid_usd"), b.get("ask_usd")) if long_ else (b.get("ask_usd"), b.get("bid_usd"))
            rows.append({"coin": p["coin"], "side": p["side"], "value": p["value"], "spread_bp": b.get("spread_bp"), "exit_usd": exit_usd, "add_usd": add_usd,
                         "exit_share": (min(1.0, exit_usd / p["value"]) if exit_usd is not None and p["value"] else None), "error": b.get("error")})
        ok = [r for r in rows if r["exit_usd"] is not None]
        tot = sum(r["value"] for r in ok)
        # the largest whole gear at which nine positions in ten (by value) could still be closed in one order inside the band
        fits = {}
        for g in (1, 2, 3, 4, 5):
            k = g / gear
            fits[g] = (sum(r["value"] for r in ok if r["value"] * k <= r["exit_usd"]) / tot) if tot else None
        return {"ok": True, "at": D.iso_now(), "band": DEPTH_BAND, "gear": gear, "rows": sorted(rows, key=lambda r: (r["exit_share"] if r["exit_share"] is not None else -1)),
                "covered": (sum(min(r["value"], r["exit_usd"]) for r in ok) / tot) if tot else None, "fits": fits,
                "median_spread_bp": (sorted(r["spread_bp"] for r in ok)[len(ok) // 2] if ok else None)}
    return D.CACHE.get("desk:liquidity", 60, build, watch=[D.APP / "desk.json"])


def testnet_markets() -> dict:
    """Every leg the running stack holds, on the account or simulated beside it, against the testnet market it trades (or would trade)
    on: is the market listed, does it take cross margin, what rests on its book, its price against mainnet's, and at which multiplier
    the leg would fit the book. Public reads. Cached two minutes."""
    def build():
        tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
        base = D.runner_dir(tn) / D.TESTNET_SUB
        gear = D.fnum(D.text(D.TESTNET / "gear.txt")) or 1.0
        A = live_account()
        if not A.get("ok"):
            return {"ok": False, "error": A.get("error")}
        if A.get("open") is None:                           # which legs are on the account is unknown: every one would read as simulated
            return {"ok": False, "error": "the open positions could not be read just now"}
        try:
            meta = _info({"type": "meta"}, True, timeout=10)
            tmid = {k: float(v) for k, v in _info({"type": "allMids"}, True, timeout=10).items()}
            mmid = {k: float(v) for k, v in _info({"type": "allMids"}, False, timeout=10).items()}
        except Exception as e:
            return {"ok": False, "error": f"the exchange did not answer: {type(e).__name__}"}
        uni = {u["name"]: u for u in meta.get("universe") or [] if not u.get("isDelisted")}
        iso = {n for n, u in uni.items() if u.get("onlyIsolated") or u.get("marginMode") in ("strictIsolated", "noCross")}
        iso |= {c for c, m in (D.jload(D.EXEC / "margin_modes.json").get("markets") or {}).items()      # isolated-only on mainnet: the copy keeps
                if isinstance(m, dict) and m.get("mode") in ("strictIsolated", "noCross")}                   # those simulated as well
        marked = D.jload(base / "no_book.json")
        try:
            from apex.live.stack_testnet import READMIT_COVER as RC, READMIT_GAP as RG, READMIT_WAIT_H as RW
        except Exception:
            RC, RG, RW = 0.5, 0.05, 2.0
        sh = D.jload(base / "shadow" / "paper_venue.json")
        spx = sh.get("px") or {}
        legs = {}
        for p in A.get("open") or []:
            if "spot" in str(p.get("coin")):
                continue
            sgn = 1 if p["side"] == "long" else -1
            legs[p["coin"]] = {"coin": p["coin"], "where": "account", "side": p["side"], "usd_1x": abs(p["value"]) / gear, "held_usd": abs(p["value"]),
                               "qty": sgn * abs(float(p["qty"])), "mark": p.get("mark"), "upnl": p.get("upnl"), "lev": p.get("lev")}
        for c, q in (sh.get("qty") or {}).items():
            q = float(q)
            if not q or c in legs:
                continue
            legs[c] = {"coin": c, "where": "simulated", "side": "long" if q > 0 else "short", "usd_1x": abs(q) * float(spx.get(c) or mmid.get(c) or 0.0)}
        books = book_depth([c for c in legs if c in uni], True)
        now = time.time()
        for c, r in legs.items():
            b = books.get(c) or {}
            r.update(listed=c in uni, isolated=c in iso, bid_usd=b.get("bid_usd"), ask_usd=b.get("ask_usd"), spread_bp=b.get("spread_bp"),
                     testnet_px=tmid.get(c), mainnet_px=mmid.get(c))
            if r["testnet_px"] and r["mainnet_px"]:
                r["gap_bp"] = (r["testnet_px"] / r["mainnet_px"] - 1) * 1e4
            depth = min(b["bid_usd"], b["ask_usd"]) if b.get("bid_usd") is not None and b.get("ask_usd") is not None else None
            r["depth_usd"] = depth
            r["fits_gear"] = (min(5.0, depth / r["usd_1x"]) if depth is not None and r["usd_1x"] else None)      # the multiplier at which one order fills it
            if r["where"] == "account" and r.get("mark") and r["mainnet_px"]:                                      # what the testnet's own price adds to the open P&L
                r["price_effect"] = r["qty"] * (float(r["mark"]) - r["mainnet_px"])
            if r["where"] == "simulated":
                t = marked.get(c)
                age_h = None
                try:
                    age_h = (now - calendar.timegm(time.strptime(str(t)[:19], "%Y-%m-%dT%H:%M:%S"))) / 3600 if t else None
                except ValueError:
                    pass
                cover = depth / (r["usd_1x"] * gear) if depth is not None and r["usd_1x"] else None
                gap = abs(r.get("gap_bp") or 0.0) / 1e4
                r["why"] = ("the hedge, simulated by design" if c == "HYPE" else "not listed on the testnet" if c not in uni
                            else "isolated margin only: kept simulated" if c in iso
                            else "no orders on its testnet book" if depth is None or depth < 10
                            else "the testnet prices it more than 5% from mainnet" if gap > RG
                            else "an order of its found no one to trade with; read again within two hours" if age_h is not None and age_h < RW
                            else f"its book holds less than half the leg at {gear:g}x" if cover is None or cover < RC
                            else "returns to the account at the next hourly pass")
        # what trading on the testnet's books has cost since the count was reset: fees, and the distance of each fill from the mid it was sent at
        costs = {"notional": 0.0, "fees": 0.0, "slippage": 0.0, "fills": 0}
        since = str(track_since(True) or "")[:19]
        for f in D.tail_jsonl(D.runner_dir(tn) / "testnet_fills.jsonl", 5000):
            try:
                if not f.get("ok") or f.get("kind") != "perp" or str(f.get("t"))[:19] < since:
                    continue
                n = float(f["filled"]) * float(f["avg_px"])
                costs["notional"] += n
                costs["fees"] += float(f.get("fee") or 0.0)
                costs["slippage"] += float(f["filled"]) * (float(f["avg_px"]) - float(f["mid"])) * int(f["side"])
                costs["fills"] += 1
            except (KeyError, TypeError, ValueError):
                continue
        costs["slip_bp"] = costs["slippage"] / costs["notional"] * 1e4 if costs["notional"] else None
        rows = sorted(legs.values(), key=lambda r: -r["usd_1x"])
        real = [r for r in rows if r["where"] == "account"]
        sim = [r for r in rows if r["where"] == "simulated"]
        can = [r for r in rows if r["listed"] and not r["isolated"] and r["coin"] != "HYPE" and r["depth_usd"] is not None]
        by_gear = {}
        for g in (1, 2, 3, 5):
            fit = [r for r in can if r["usd_1x"] * g <= r["depth_usd"]]
            by_gear[g] = {"legs": len(fit), "usd": sum(r["usd_1x"] * g for r in fit)}
        why = {}
        for r in sim:
            why[r["why"]] = why.get(r["why"], 0.0) + r["usd_1x"]
        return {"ok": True, "at": D.iso_now(), "gear": gear, "band": DEPTH_BAND, "rows": rows, "by_gear": by_gear, "costs": costs, "since": since,
                "real": {"legs": len(real), "usd": sum(r["held_usd"] for r in real), "upnl": sum(r.get("upnl") or 0.0 for r in real),
                         "price_effect": sum(r.get("price_effect") or 0.0 for r in real)},
                "simulated": {"legs": len(sim), "usd_1x": sum(r["usd_1x"] for r in sim), "why": why}, "book_usd_1x": sum(r["usd_1x"] for r in rows)}
    return D.CACHE.get("desk:testnet_markets", 120, build, watch=[D.APP / "desk.json"])


def latency_probe(n: int = 8) -> dict:
    """How long this machine takes to reach Hyperliquid, split into its parts, so a decision about speed rests on a measurement:
    the TCP connect (one round trip to the nearest edge), a first request on a new connection (connect + TLS + the request, which is what
    every requests.post and urlopen call in this codebase pays), and n requests on one kept-alive connection (what a session would pay).
    Public reads of allMids only. Nothing is cached: it is run on request."""
    import http.client
    import socket
    import ssl
    import statistics
    out = {"ok": True, "at": D.iso_now(), "n": n}
    body = json.dumps({"type": "allMids"}).encode()
    for name, host in (("mainnet", "api.hyperliquid.xyz"), ("testnet", "api.hyperliquid-testnet.xyz")):
        v: dict = {"host": host}
        try:
            v["ip"] = socket.gethostbyname(host)
            tc = []
            for _ in range(4):
                t0 = time.perf_counter()
                sk = socket.create_connection((host, 443), timeout=8)
                tc.append((time.perf_counter() - t0) * 1000)
                sk.close()
            v["tcp_connect_ms"] = round(statistics.median(tc), 1)
            new = []
            for _ in range(3):                                # a new connection each time, as requests.post does
                t0 = time.perf_counter()
                c = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
                c.request("POST", "/info", body, {"Content-Type": "application/json"})
                r = c.getresponse()
                r.read()
                new.append((time.perf_counter() - t0) * 1000)
                c.close()
            v["new_connection_ms"] = round(statistics.median(new), 1)
            c = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
            keep, hdr = [], {}
            for i in range(n + 1):
                t0 = time.perf_counter()
                c.request("POST", "/info", body, {"Content-Type": "application/json"})
                r = c.getresponse()
                r.read()
                if i:                                         # the first one pays the handshake
                    keep.append((time.perf_counter() - t0) * 1000)
                hdr = {k.lower(): val for k, val in r.getheaders() if k.lower() in ("via", "x-cache", "x-amz-cf-pop", "server", "cf-ray")}
            c.close()
            keep.sort()
            v.update(kept_alive_ms=round(statistics.median(keep), 1), kept_alive_min_ms=round(keep[0], 1), kept_alive_max_ms=round(keep[-1], 1), edge=hdr)
        except Exception as e:
            v["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        out[name] = v
    return out


def builder_check() -> dict:
    """Can the builder markets the stack holds (commodities, indices, FX: xyz:...) be traded on the mainnet account and rehearsed on the
    testnet? Public reads only: each venue's builder dexes, the xyz universe with margin mode and top leverage, the book for the stack's
    legs at the pilot's size, and whether the installed ccxt lists those markets. Nothing is signed. Cached ten minutes."""
    def build():
        out: dict = {"ok": True, "at": D.iso_now()}
        try:
            from apex.live import mainnet as mn
            cap = float(mn.config()["cap_usd"])
        except Exception:
            cap = 5000.0
        tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
        pv = D.jload(D.runner_dir(tn) / "paper_venue.json")
        eq = D.fnum(D.jload(D.runner_dir(tn) / "last_fast.json").get("equity")) or 0.0
        legs = {c: float(q) * float((pv.get("px") or {}).get(c) or 0.0) / eq * cap for c, q in (pv.get("qty") or {}).items() if ":" in c and float(q) and eq}
        out["legs"] = {c: round(v, 2) for c, v in legs.items()}
        for name, testnet in (("mainnet", False), ("testnet", True)):
            v: dict = {}
            try:
                dexs = _info({"type": "perpDexs"}, testnet, timeout=10)
                v["dexes"] = [d.get("name") for d in dexs if isinstance(d, dict)]
                meta = _info({"type": "meta", "dex": "xyz"}, testnet, timeout=10)
                uni = {u["name"]: u for u in meta.get("universe") or [] if not u.get("isDelisted")}
                v["collateral_token"] = meta.get("collateralToken")
                v["markets"] = len(uni)
                v["listed"] = sorted(c for c in legs if c in uni)
                v["missing"] = sorted(c for c in legs if c not in uni)
                books = book_depth(v["listed"], testnet, 0.005)
                v["rows"] = [{"coin": c, "usd": round(abs(legs[c]), 2), "mode": uni[c].get("marginMode") or ("isolated only" if uni[c].get("onlyIsolated") else "cross"),
                              "max_lev": uni[c].get("maxLeverage"), "spread_bp": (books.get(c) or {}).get("spread_bp"),
                              "depth_usd": ((books.get(c) or {}).get("ask_usd") if legs[c] > 0 else (books.get(c) or {}).get("bid_usd")),
                              "error": (books.get(c) or {}).get("error")} for c in v["listed"]]
            except Exception as e:
                v["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            out[name] = v
        try:                                                  # does the installed ccxt list these markets, and under which symbols
            import ccxt
            c: dict = {"version": getattr(ccxt, "__version__", None)}
            for label, opts in (("default", {}), ("hip3_xyz", {"fetchMarkets": {"hip3": {"dexes": ["xyz"]}}})):
                try:
                    ex = ccxt.hyperliquid({"options": opts})
                    ex.load_markets()
                    syms = [m["symbol"] for m in ex.markets.values() if "XYZ" in str(m.get("symbol", "")).upper() and m.get("swap")]
                    f = getattr(ex, "coin_to_market_id", None)
                    mapped = {}
                    for coin in list(legs)[:12]:
                        try:
                            sym = f(coin) if f else None
                        except Exception as e:
                            sym = f"error {type(e).__name__}"
                        mapped[coin] = [sym, bool(sym in ex.markets)]
                    c[label] = {"markets": len(ex.markets), "xyz_symbols": len(syms), "sample": syms[:4], "mapped": mapped}
                except Exception as e:
                    c[label] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
            out["ccxt"] = c
        except Exception as e:
            out["ccxt"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        return out
    return D.CACHE.get("desk:builder_check", 600, build)


def mainnet_liquidity() -> dict:
    """The dry run's orders (the first real pass at the cap) against mainnet's own order books: for each, what rests on the side it
    would take within the 0.5 % a mainnet order may pay. Public reads, no key. Cached five minutes."""
    def build():
        try:
            from apex.live import mainnet as mn
            d = D.jload(mn.DRY)
        except Exception as e:
            return {"ok": False, "error": type(e).__name__}
        legs = d.get("legs") or []
        if not legs:
            return {"ok": False, "error": "run the dry run first"}
        band = 0.005
        books = book_depth(sorted({x["coin"] for x in legs}), False, band)
        rows = []
        for x in legs:
            b = books.get(x["coin"]) or {}
            depth = b.get("ask_usd") if x["side"] > 0 else b.get("bid_usd")
            rows.append({"coin": x["coin"], "side": "buy" if x["side"] > 0 else "sell", "usd": abs(x["usd"]), "spread_bp": b.get("spread_bp"),
                         "depth_usd": depth, "cover": (depth / abs(x["usd"])) if depth is not None and x["usd"] else None, "error": b.get("error")})
        ok = [r for r in rows if r["cover"] is not None]
        tiers: dict = {}
        try:                                                  # the exchange's position-size limit at top leverage, against the largest position
            lim = size_limits([x["coin"] for x in legs], False)
            capped = sorted(((v, c) for c, v in lim.items() if v is not None))
            biggest = max((abs(x["usd"]) for x in legs), default=0.0)
            tiers = {"read": len(lim), "limited": len(capped), "lowest_usd": capped[0][0] if capped else None, "lowest_coin": capped[0][1] if capped else None,
                     "largest_position_usd": biggest, "over": sorted(c for c, v in lim.items() if v is not None and biggest > v)}
        except Exception as e:
            tiers = {"error": type(e).__name__}
        return {"ok": True, "at": D.iso_now(), "dry_ran": d.get("ran"), "band": band, "orders": len(rows), "read": len(ok), "tiers": tiers,
                "fillable": sum(1 for r in ok if r["cover"] >= 1), "thinnest": sorted(ok, key=lambda r: r["cover"])[:8],
                "unread": [r["coin"] for r in rows if r["cover"] is None],
                "median_spread_bp": (sorted(r["spread_bp"] for r in ok)[len(ok) // 2] if ok else None),
                "worst_spread_bp": max((r["spread_bp"] for r in ok), default=None),
                "median_cover": (sorted(r["cover"] for r in ok)[len(ok) // 2] if ok else None), "total_usd": sum(r["usd"] for r in rows)}
    return D.CACHE.get("desk:mainnet_liquidity", 300, build)


def engine() -> dict:
    """The trading loop's last pass, for the desk's status line: did it trade on the account, and if not, why."""
    try:
        ln = D.tail_lines(D.TESTNET / "loop.log", 1)[-1]
        ts, _, body = ln.partition(" ")
        j = json.loads(body)
        t = j.get("testnet") or {}
        on = j.get("status") != "fallback_paper" and bool(t)
        # No figure for the simulated legs here: paper_venue's equity is the perp side alone, cumulative since the shadow began, and left
        # the HYPE spot leg out (+$4,997 shown against +$687 with it, 2026-11-18). The page takes them from the full stack (shadow_view).
        return {"at": ts[:19] + "Z", "status": j.get("status"), "reason": j.get("reason"), "failed": j.get("failed"), "trigger": j.get("trigger"),
                "gear": t.get("gear"), "real_legs": len(t.get("real_legs") or []), "shadow_legs": len(t.get("shadow_legs") or []), "on_account": on,
                "age_s": time.time() - calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))}
    except Exception as e:
        return {"error": type(e).__name__}


# Which dollars an equity counts (2026-11-18 lane H audit): this desk counts spot USDC, USDT and USDH on both accounts, as the testnet copy
# does (stack_testnet.account_value); the mainnet pilot sizes on spot USDC alone (live.mainnet.account_read). The desk says so.
EQUITY_COUNTS = {True: "spot USDC + USDT + USDH, as the testnet copy counts it",
                 False: "USDC + USDT + USDH here; the mainnet pilot counts USDC only"}


# The mainnet account's desk build reads about 100 weight from mainnet (fills, funding, ledger, history, the account), and the warm thread
# asked for it every 20 s whether anyone looked or not (2026-11-18 lane F audit). It is rebuilt every 20 s only while the pilot is armed
# (then the desk shows it), otherwise every MN_DESK_TTL_S.
MN_DESK_TTL_S = 60.0


def mainnet_watched() -> bool:
    """The pilot is armed: the desk shows the mainnet account, so its figures are kept as fresh as the testnet's."""
    try:
        from apex.live import mainnet as mn
        return bool(mn.armed())
    except Exception:
        return False


def live_account(address: Optional[str] = None, testnet: bool = True, info=None, label: Optional[str] = None) -> dict:
    """One live account as the exchange reports it: every fill and funding payment since it began, positions open and closed,
    win rate. Works the same for the testnet account and the mainnet account. Cached 20 s."""
    addr = address or (D.testnet_address() if testnet else None)
    name = label or ("testnet account" if testnet else "mainnet account")
    venue = "Hyperliquid testnet" if testnet else "Hyperliquid mainnet"
    if not addr:
        return {"ok": False, "book": name, "venue": venue, "error": "no account address yet"}
    keep = info is None                                   # the real exchange: remember what was read; a stand-in in tests: read it all
    if info is None:
        def info(body, _testnet=testnet):                 # each request's time, for /api/desk/timings
            import time as _t
            a = _t.time()
            try:
                return _info(body, _testnet)
            finally:
                k = f"req.{'tn' if _testnet else 'mn'}.{body.get('type')}"
                TIMINGS[k] = round(TIMINGS.get(k, 0) + _t.time() - a, 2)

    def build():
        try:
            fills = _paged(info, "userFillsByTime", addr, 2000, lambda f: (f.get("tid"), f.get("hash"), f.get("oid"), f.get("time")), keep=keep, testnet=testnet)
        except Exception:
            try:
                fills = info({"type": "userFills", "user": addr}) or []
            except Exception as e:
                return {"ok": False, "book": name, "venue": venue, "error": f"{type(e).__name__}: {str(e)[:160]}", "at": D.iso_now()}
        try:
            funding = _paged(info, "userFunding", addr, 500, lambda f: (f.get("hash"), f.get("time"), (f.get("delta") or {}).get("coin")), keep=keep, testnet=testnet)
            funding_error = None
        except Exception as e:
            # the payments could not be read: funding (and realized, which holds it) is unknown for this build, never a silent zero
            funding, funding_error = [], f"the funding payments could not be read ({type(e).__name__})"
        try:
            st = account_state(addr, testnet, info)
        except Exception as e:
            # positions unknown (None), never an empty list: an empty list read as "no open positions", open P&L $0.00, exposure 0
            st = {"equity": None, "positions": None, "upnl": None, "error": f"{type(e).__name__}"}
        read_ms = int(time.time() * 1000)                       # when the account was read: the desk says how old a figure served from the cache is
        RAW[(addr, testnet)] = (fills, funding)                 # the export lists every record, spot included
        # On the testnet the system trades perps only (its spot hedge is simulated), so a spot fill there is the owner converting faucet
        # tokens to dollars, not a trade: counted apart. 2026-11-17: 207 spot fills sold $202,054 of tokens for the top-up, fee $141.44,
        # and were being counted as trading fees.
        conv = [f for f in fills if is_spot(f.get("coin"))] if testnet else []
        if conv:
            fills = [f for f in fills if not is_spot(f.get("coin"))]
        conversions = {"fills": len(conv), "notional": sum(_f(f.get("sz")) * _f(f.get("px")) for f in conv), "fees": sum(_f(f.get("fee")) for f in conv),
                       "last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(int(f.get("time") or 0) for f in conv) / 1000))} if conv else None
        log_key = ("tn" if testnet else "mn") + addr[-6:]
        if keep and st.get("equity_ok") and st.get("equity"):   # never a value from a read that failed part-way
            log_equity(log_key, int(time.time() * 1000), st.get("equity"))
        ep = episodes(fills, name, funding)
        history, history_note = {}, None
        try:                                                # the exchange's own P&L and account-value history, per period
            raw = info({"type": "portfolio", "user": addr}) or []
            items = raw.items() if isinstance(raw, dict) else raw
            for item in items:
                period, h = item[0], item[1]
                history[period] = {"pnl": [[int(t), _f(v)] for t, v in (h.get("pnlHistory") or [])],
                                   "value": [[int(t), _f(v)] for t, v in (h.get("accountValueHistory") or [])]}
                # the exchange pads a history with zeros from before the account existed
                history[period]["from"] = next((t for t, v in history[period]["value"] if v > 1), None)
            if not history:
                history_note = f"portfolio returned {type(raw).__name__} {str(raw)[:120]}"
            elif st.get("mode") == "unifiedAccount" and st.get("equity"):
                # unified: the perp history's account value is only the perp part of the dollars, and the full history counts faucet
                # tokens. Trading is all on perps, so the perp P&L is right: value then = value now - P&L made since then.
                for period, h in history.items():
                    if period.startswith("perp") and h["pnl"]:
                        last = h["pnl"][-1][1]
                        h["value"] = [[t, st["equity"] - (last - v)] for t, v in h["pnl"] if h["from"] is None or t >= h["from"]]
                history_note = "unified account: value rebuilt from today's balance and the perp P&L"
        except Exception as e:
            history_note = f"{type(e).__name__}: {str(e)[:160]}"
        transfers, transfers_error = [], None               # deposits, withdrawals and moves between the account's perp and spot sides
        flows_known, flows_stale = True, None
        try:
            ledger = _paged(info, "userNonFundingLedgerUpdates", addr, 500,
                            lambda x: (x.get("hash"), x.get("time"), (x.get("delta") or {}).get("type"), str((x.get("delta") or {}).get("usdc"))), keep=keep, testnet=testnet)
            for x in ledger:
                dl = x.get("delta") or {}
                kind = str(dl.get("type") or "")
                usd = _f(dl.get("usdc"))
                if kind == "accountClassTransfer":
                    usd = usd if dl.get("toPerp") else -usd
                elif kind in ("withdraw", "subAccountTransfer", "send", "spotTransfer") and str(dl.get("user") or "").lower() == addr.lower():
                    usd = -abs(usd)
                elif kind == "withdraw":
                    usd = -abs(usd)
                t_ms = int(x.get("time") or 0)
                transfers.append({"t": _iso(t_ms), "t_ms": t_ms, "kind": kind, "usd": usd, "ext": external_flow(dl, addr, testnet),
                                  "to_perp": dl.get("toPerp"), "raw": {k: v for k, v in dl.items() if k not in ("user", "destination")}})
            _TRANSFERS[(addr, testnet)] = (int(time.time() * 1000), transfers)
        except Exception as e:
            # Money paid in or out since the reset is then unknown, and so is the P&L since it (2026-11-18 review: a $1,000 deposit read as
            # +$1,000 of "exact" P&L when the first read after a restart failed). A list read in this process in the last ten minutes
            # stands in, and the figure is no longer called exact; with none, no figure is given.
            transfers_error = f"{type(e).__name__}: {str(e)[:120]}"
            kept_at, kept = _TRANSFERS.get((addr, testnet)) or (0, [])
            if kept_at and int(time.time() * 1000) - kept_at <= TRANSFERS_STALE_MS:
                transfers, flows_stale = list(kept), _iso(kept_at)
            else:
                transfers, flows_known = [], False
        now_ms = int(time.time() * 1000)
        reset = track_reset(testnet)
        since, track_ms = reset["since"], int(reset["ms"] or 0)
        marks0 = track_marks(testnet)
        held0 = positions_at(fills, track_ms) if (reset["explicit"] and track_ms) else {}
        unmarked = sorted(c for c in held0 if c not in marks0)          # held at the reset, no price then saved: counted as the exchange does
        fresh = (episodes(fills, name, funding, rebase=marks0, rebase_ms=track_ms, unmarked={c: held0[c] for c in unmarked})
                 if (marks0 and track_ms) else None)
        # After a reset everything shown counts from it (the owner, 2026-11-18). acc is the one account of the period the page reads:
        # counted from the marks at the reset when positions were held then, otherwise from the exchange's own closed P&L.
        acc = fresh if fresh is not None else ep
        rows = [r for r in acc["realized"] if r["t"] >= track_ms]            # every fill since the tracking start, with what it realized
        tr_fills = [r["fill"] for r in rows]
        tr_funding = [x for x in funding if int(x.get("time") or 0) >= track_ms]
        closed_all = ep["closed"]                           # the whole history at original entries: the accounting export
        closed = [c for c in acc["closed"] if c["closed_ms"] >= track_ms]
        feed = []
        for r in rows[-150:][::-1]:
            f = r["fill"]
            px, sz = _f(f.get("px")), _f(f.get("sz"))
            dirn = str(f.get("dir") or "")
            closing = r["reducing"] or (fresh is None and ("Close" in dirn or ">" in dirn))
            feed.append({"t": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(r["t"] / 1000)), "coin": f.get("coin"), "dir": dirn,
                         "side": "buy" if f.get("side") == "B" else "sell", "qty": sz, "px": px, "usd": sz * px,
                         "pnl": r["gross"] if closing else None, "fee": r["fee"],
                         "pnl_exchange": _f(f.get("closedPnl")) if (closing and fresh is not None) else None})

        def window(since_ms: int) -> dict:
            """Everything that happened from since_ms on: closed positions by their closing time, and what each fill realized, its fee
            and each funding payment by theirs (so a partial close of a position still open is in Realized). No window reaches back past
            the tracking start (2026-11-18: "all time starts from today along with 24 hr and 7 days")."""
            since_ms = max(0, track_ms, since_ms)
            cl = [c for c in closed if c["closed_ms"] >= since_ms]
            rs = [r for r in rows if r["t"] >= since_ms]
            fu = [x for x in tr_funding if int(x.get("time") or 0) >= since_ms]
            gross, fees, fund = sum(r["gross"] for r in rs), sum(r["fee"] for r in rs), sum(_f((x.get("delta") or {}).get("usdc")) for x in fu)
            w = stats(cl)
            if funding_error:
                fund = None
            w.update(closed_pnl=gross, fees=fees, funding=fund, net_realized=(gross - fees + fund) if fund is not None else None, fills=len(rs), since=_iso(since_ms),
                     from_reset=since_ms == track_ms, notional=sum(_f(r["fill"].get("sz")) * _f(r["fill"].get("px")) for r in rs))
            return w
        starts = {"track": track_ms, "1d": max(track_ms, now_ms - 86_400_000), "2d": max(track_ms, now_ms - 2 * 86_400_000),
                  "7d": max(track_ms, now_ms - 7 * 86_400_000), "all": track_ms}
        windows = {k: window(v) for k, v in starts.items()}

        # Open positions. Reset with positions held: each is shown from its mark at the reset (the exchange's figure from the original
        # entry is kept beside it), so the tile, the table and P&L by market are one figure.
        # The positions could not be read (the clearinghouse read failed): every figure made from them is unknown, never zero.
        pos_known = st.get("positions") is not None
        positions, upnl_now = list(st.get("positions") or []), (st.get("upnl") if pos_known else None)
        if fresh is not None and pos_known:
            shown = []
            for p in positions:
                e = fresh["open_episodes"].get(p.get("coin"))
                if e and e.get("avg") and p.get("mark") and not is_spot(p.get("coin")):
                    q = abs(_f(p.get("qty"))) * (1 if p.get("side") == "long" else -1)
                    p = {**p, "upnl_entry": p.get("upnl"), "entry_exchange": p.get("entry"), "entry": e["avg"], "upnl": q * (_f(p.get("mark")) - e["avg"])}
                shown.append(p)
            positions, upnl_now = shown, sum(_f(p.get("upnl")) for p in shown)
        opens = [{**p, "book": name} for p in positions] if pos_known else None

        # Money paid in or out since the tracking start. P&L since a reset is equity now, less the balance at the reset, less what was
        # paid in since (plus what was taken out). A move between the account's own spot and perp sides is neither.
        eq, base_eq = st.get("equity"), track_base(testnet)
        flows = [x for x in transfers if x["t_ms"] >= track_ms and x.get("ext") != 0.0]
        unknown = sorted({x["kind"] for x in flows if x.get("ext") is None})
        conv_net = sum(_conversion_dollars(f) for f in conv if int(f.get("time") or 0) >= track_ms)
        net_ext = sum(x["ext"] for x in flows if x.get("ext") is not None) + conv_net
        events = sorted([[x["t_ms"], x["ext"]] for x in flows if x.get("ext") is not None]
                        + [[int(f.get("time") or 0), _conversion_dollars(f)] for f in conv if int(f.get("time") or 0) >= track_ms])
        moved = [x["t_ms"] for x in transfers if x.get("ext") != 0.0]
        conv_ms = max((int(f.get("time") or 0) for f in conv), default=0)
        readings_from = max([track_ms if base_eq else 0, conv_ms] + moved)   # equity moves with P&L alone only after the last money movement
        readings = equity_log(log_key) if (keep and flows_known) else []
        if base_eq and track_ms >= readings_from and flows_known:
            readings = sorted([[track_ms, base_eq]] + [r for r in readings if r[0] > track_ms])
        by_equity = bool(base_eq) and eq is not None and not unknown and flows_known     # equity less the balance less the money moved
        exact = by_equity and not flows_stale
        total_error = None
        if not flows_known:
            total_error = (f"the deposits and withdrawals since the reset could not be read ({transfers_error}), so the P&L since the reset "
                           f"is not known until the next read")
        elif flows_stale:
            total_error = f"the deposits and withdrawals could not be read just now: counted as read at {flows_stale}"
        elif unknown:
            total_error = f"the ledger holds {', '.join(unknown)}, which this cannot place as money in or out: the P&L is the exchange's history, not exact" 
        curves = {}
        for k, since_ms in starts.items():
            cv = pnl_curve(history, "perp" if testnet else "", since_ms, now_ms, eq, rebuilt=testnet or bool(st.get("unified")),
                           readings=readings, readings_from=readings_from)
            if since_ms == track_ms and by_equity:
                cv["total"] = eq - base_eq - net_ext                        # exact: equity now less the balance the count was reset at
                cv["src"] = "equity" if exact else "equity, money moved as last read"
            if k != "2d":                                                 # the page draws track, 24 hours, 7 days and all time
                curves[k] = cv
            if since_ms == track_ms and not flows_known:
                cv["total"], cv["src"] = None, None                       # money moved since the reset is unknown: no figure, a reason
            w = windows[k]
            w["total_pnl"] = cv.get("total")                              # realized and open together, as the exchange counts it
            w["open_change"] = (cv["total"] - w["net_realized"]) if (cv.get("total") is not None and w["net_realized"] is not None) else None
            if since_ms == track_ms:
                # from the tracking start the open part is the open P&L shown now; anything left over (a mark read a moment
                # apart from the balance, a rounding) is named rather than folded into "open positions"
                w["exact"] = cv.get("src") == "equity" and exact
                w["open_pnl"] = upnl_now
                w["residual"] = (w["open_change"] - upnl_now) if (w["open_change"] is not None and upnl_now is not None) else None
        s = dict(windows["track"])

        # P&L by market since tracking began: what each fill realized less its fee, plus funding, plus what its open position shows now
        by = {}
        row = lambda c: by.setdefault(c, {"coin": c, "realized": 0.0, "open": 0.0, "volume": 0.0})
        for r in rows:
            b = row(r["coin"])
            b["realized"] += r["gross"] - r["fee"]
            b["volume"] += _f(r["fill"].get("sz")) * _f(r["fill"].get("px"))
        for x in tr_funding:
            row((x.get("delta") or {}).get("coin"))["realized"] += _f((x.get("delta") or {}).get("usdc"))
        for p in positions:
            row(p["coin"])["open"] += p.get("upnl") or 0.0
        by_coin = sorted(({**r, "total": r["realized"] + r["open"]} for r in by.values()), key=lambda r: -r["total"])
        if not pos_known:                                   # what each market holds open is unknown: its total is its realized part only, said so
            by_coin = [{**r, "open": None, "realized_only": True} for r in by_coin]

        # fills and traded value per hour, the last 24 hours (never from before the tracking start)
        hour0 = (now_ms // 3_600_000 - 23) * 3_600_000
        act = [[hour0 + i * 3_600_000, 0, 0.0] for i in range(24)]
        for r in rows:
            if r["t"] >= hour0:
                b = act[min(23, (r["t"] - hour0) // 3_600_000)]
                b[1] += 1
                b[2] += _f(r["fill"].get("sz")) * _f(r["fill"].get("px"))
        notional = sum(_f(f.get("sz")) * _f(f.get("px")) for f in tr_fills)
        execution = {"fills": len(tr_fills), "notional": notional, "since": _iso(track_ms),
                     "fee_bp": (sum(_f(f.get("fee")) for f in tr_fills) / notional * 1e4) if notional else None,
                     "taker_share": (sum(1 for f in tr_fills if f.get("crossed")) / len(tr_fills)) if tr_fills else None,
                     "avg_fill_usd": (notional / len(tr_fills)) if tr_fills else None}

        # A reset without the marks of the positions held then cannot count them from the reset: say so instead of quietly showing
        # their P&L from the original entry.
        warning = None
        if reset["error"]:
            warning = (f"The reset time in state/app/desk.json (\"{reset['error']}\") could not be read, so the count starts at the "
                       f"built-in date instead. Write it as 2026-11-18T02:11:00Z.")
        elif reset["explicit"] and track_ms and unmarked:
            n, them = len(unmarked), ("them" if len(unmarked) != 1 else "it")
            warning = (f"The count was reset while {n} position{'s were' if n != 1 else ' was'} open ({', '.join(unmarked[:6])}"
                       f"{'…' if n > 6 else ''}) but no price at the reset was saved for {them}. {'Each' if n != 1 else 'It'} is counted as the exchange "
                       f"counts it, from {'its' if n == 1 else 'their'} original entry: realized, open P&L, closed positions and P&L by market include "
                       f"what {them} made or lost before the reset. The total since the reset (equity less the reset balance) does not, so the "
                       f"two differ by that amount, shown as \"not split by market\" (or \"other\"). Reset again to save the prices.")
        first_ms = min((r["t"] for r in rows), default=None)
        mf = None
        if testnet and track_ms:                           # the testnet's funding re-priced at mainnet's rates (see funding_at_mainnet)
            coins = sorted({str((x.get("delta") or {}).get("coin")) for x in tr_funding if (x.get("delta") or {}).get("coin")})
            if coins and keep:
                _start_mf_refresh(coins, track_ms - 3_600_000)
            mf = funding_at_mainnet(tr_funding)
        tm = None
        if testnet and track_ms and not pos_known:         # what is held now is unknown: no comparison (an empty list read as a full sell)
            tm = {"ok": False, "error": "the open positions could not be read"}
        elif testnet and track_ms:                         # the same trades at mainnet's prices (see trades_at_mainnet)
            coins = sorted({str(f.get("coin")) for f in tr_fills} | set(marks0) | {str(p.get("coin")) for p in opens if "spot" not in str(p.get("coin"))})
            if coins and keep:
                _start_m1_refresh(coins, track_ms)
            try:
                held = [p for p in opens if "spot" not in str(p.get("coin"))]
                mids = _trade_mids([str(p["coin"]) for p in held]) if held else {}
                # held at the start without a saved price: named, never priced as bought for nothing
                held_start = held0 if (reset["explicit"] and track_ms) else positions_at(fills, track_ms)
                tm = trades_at_mainnet(tr_fills, marks0, held, track_ms, mids=mids, unmarked=[c for c in held_start if c not in marks0])
            except Exception as e:
                tm = {"ok": False, "error": f"mainnet prices could not be read ({type(e).__name__})"}
        return {"ok": True, "book": name, "at": D.iso_now(), "venue": venue, "address": addr[:6] + "…" + addr[-4:], "testnet": testnet,
                "equity": eq, "equity_error": st.get("error"), "perp_value": st.get("perp_value"), "spot_value": st.get("spot_value"),
                "equity_counts": EQUITY_COUNTS[bool(testnet)],
                "upnl": upnl_now, "upnl_exchange": st.get("upnl"), "rebased": fresh is not None, "positions_known": pos_known,
                "read_ms": read_ms,
                "mode": st.get("mode"), "unified": bool(st.get("unified")), "margin_used": st.get("margin_used"), "available": st.get("available"),
                "maintenance": st.get("maintenance"), "raw": st.get("raw"), "curves": curves, "by_coin": by_coin, "activity": act,
                "conversions": conversions, "baseline_equity": base_eq, "reset": bool(reset["explicit"]), "reset_warning": warning,
                "flows": {"net": net_ext if flows_known else None, "count": len(flows) + sum(1 for f in conv if int(f.get("time") or 0) >= track_ms),
                          "unknown": unknown, "error": transfers_error, "known": flows_known, "stale": flows_stale,
                          "events": events if flows_known else None},
                "total_error": total_error, "unmarked": unmarked, "funding_error": funding_error,
                "open": opens, "closed": closed, "closed_all": closed_all, "feed": feed, "stats": s, "windows": windows, "execution": execution,
                "track_since": since or (_iso(min(int(f.get("time") or 0) for f in fills)) if fills else None),
                "history": history, "history_note": history_note, "transfers": transfers[-50:],
                "fills": len(rows), "fills_all": len(fills), "funding_payments": len(tr_funding), "funding_payments_all": len(funding),
                "funding_mainnet": mf, "trades_mainnet": tm,
                "first": time.strftime("%Y-%m-%d", time.gmtime(first_ms / 1000)) if first_ms is not None else None}
    return D.CACHE.get(f"desk:live:{addr}:{testnet}", 20 if (testnet or mainnet_watched()) else MN_DESK_TTL_S, build, watch=[D.APP / "desk.json"])


# ------------------------------------------------------------------------------------------------ the testnet's funding at mainnet's rates
# 2026-11-18: the testnet account paid $335 of funding in its first 7 hours after the reset, where the same positions at Hyperliquid's
# resting rate would have paid about $8: thin testnet books put several coins' funding at 500-1,300 % a year, often against the side the
# carry sleeve takes on mainnet. Mainnet will not charge that, so the desk also shows each payment re-priced at mainnet's rate for the
# same coin and hour (payment x mainnet rate / testnet rate: the size and the oracle price cancel out). Rates come from mainnet's public
# fundingHistory, cached per coin under state/app/cache/mainnet_funding and refreshed off the request path at most once an hour.

MFUND_DIR = "mainnet_funding"
MFUND_PAGE = 500
_MF_RUNNING = {"on": False}
_MF_LOCK = threading.Lock()
# Paced (2026-11-18 lane F audit: the warm thread sent one fundingHistory per coin ever funded back to back, about 2,300 weight a burst
# and 9,900 from a cold cache against Hyperliquid's 1,200 a minute per IP, which the fund tick and the live loops share, and under a 429
# sent them all again 15 s later). Now: MF_PACE_S between requests, at most MF_ROUND_MAX requests a round (the coins asked longest ago
# first), each coin's attempt recorded so a failed one waits MF_RETRY_MS, and the round stops at the first 429 with a backoff that
# doubles from MF_BACKOFF_MIN_S to MF_BACKOFF_MAX_S, kept on disk so a restart honours it. The pacing is one for the whole module (the
# funding and the minutes refreshes run in two threads and share it: review of c6cca81, a second thread doubled the rate), at a 20-weight
# request every MF_PACE_S, about a third of the 1,200 a minute. When apex.ratelimit (the cross-process budget) is there, each request also
# asks it at research priority without waiting, and a round that is refused stops and comes back later.
MF_PACE_S = 3.0
MF_ROUND_MAX = 40
MF_RETRY_MS = 15 * 60_000
MF_BACKOFF_MIN_S = 60.0
MF_BACKOFF_MAX_S = 3600.0
MF_BACKOFF = "_backoff.json"


_MN_PACER = {"next": 0.0}               # the earliest moment (monotonic) this module's next mainnet history request may go
_MN_PACER_LOCK = threading.Lock()


def _mn_gate(body: dict, pace: float, sleep, budget: bool) -> bool:
    """Before one mainnet history request: wait this module's turn (one request every `pace` s across all its threads), then, when
    `budget` (the real exchange) and apex.ratelimit is importable, ask the shared budget without waiting. False: the budget yields, so
    the request is not sent and the round stops."""
    if pace:
        with _MN_PACER_LOCK:
            now = time.monotonic()
            wait = max(0.0, _MN_PACER["next"] - now)
            _MN_PACER["next"] = max(now, _MN_PACER["next"]) + pace
        if wait:
            sleep(wait)
    if not budget:
        return True
    try:
        from apex import ratelimit as RL
    except ImportError:
        return True
    try:
        return bool(RL.acquire(20, "research", bucket="mainnet", block=False))
    except TypeError:                                   # an older signature
        return bool(RL.acquire(20, "research", block=False))
    except Exception:                                   # a broken budget never stops the page; the pacing above still holds
        return True


def _is_429(e: BaseException) -> bool:
    return getattr(e, "code", None) == 429 or "429" in str(e) or "Too Many Requests" in str(e)


def _mf_backoff_path() -> Path:
    return D.APP / "cache" / MFUND_DIR / MF_BACKOFF


def _mf_backoff(now_ms: int, hit: Optional[bool] = None) -> int:
    """The time (ms) before which no mainnet history is asked for. hit True: a 429 just now, so the wait doubles (from MF_BACKOFF_MIN_S
    up to MF_BACKOFF_MAX_S); hit False: a round got through, so it is cleared. Kept on disk."""
    p = _mf_backoff_path()
    rec = D.jload(p)
    if hit is None:
        return int(rec.get("until") or 0)
    if hit:
        delay = min(MF_BACKOFF_MAX_S, max(MF_BACKOFF_MIN_S, 2 * float(rec.get("delay") or 0.0)))
        rec = {"until": now_ms + int(delay * 1000), "delay": delay, "at": now_ms}
    elif not rec:
        return 0
    else:
        rec = {}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(p, json.dumps(rec))
    except OSError:
        pass
    return int(rec.get("until") or 0)


def _mf_path(coin: str) -> Path:
    return D.APP / "cache" / MFUND_DIR / (re.sub(r"[^A-Za-z0-9_.-]", "_", coin) + ".json")


def mainnet_rates(coin: str) -> Dict[int, float]:
    """{hour start in ms: mainnet funding rate} from the cache; empty when not fetched or not listed on mainnet."""
    rec = D.jload(_mf_path(coin))
    return {int(t) // 3_600_000 * 3_600_000: float(r) for t, r in rec.get("rows") or []}


def refresh_mainnet_rates(coins, start_ms: int, info=None, now_ms: Optional[int] = None, pace_s: Optional[float] = None,
                          max_requests: int = MF_ROUND_MAX, sleep=None) -> dict:
    """Fetches each coin's mainnet funding history from its cached last hour (or start_ms) to now and appends it. A coin mainnet does not
    list (an error or nothing at all from its start) is marked and asked again after 6 hours. Returns {coin: rows added or the reason}.
    Paced (see MF_PACE_S): pace_s between requests (MF_PACE_S against the exchange; none for a stand-in info unless given), at most
    max_requests a round, a coin tried in the last MF_RETRY_MS left for later, and nothing at all during a 429 backoff."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    ask = info or (lambda body: _info(body, False))
    pace = (MF_PACE_S if info is None else 0.0) if pace_s is None else float(pace_s)
    sleep = sleep or time.sleep
    out = {}
    until = _mf_backoff(now_ms)
    if now_ms < until:
        return {"_backoff": f"rate limited: no mainnet funding read before {_iso(until)}"}
    sent, limited, yielded = 0, False, False
    due = []
    for coin in sorted(set(coins)):
        rec = D.jload(_mf_path(coin))
        rows = [list(x) for x in rec.get("rows") or []]
        if rec.get("missing") and now_ms - int(rec.get("checked") or 0) < 6 * 3_600_000:
            out[coin] = "not on mainnet"
            continue
        last = max((int(t) for t, _ in rows), default=None)
        if last is not None and now_ms - last < 3_600_000 + 300_000:     # the latest settled hour is already here
            out[coin] = 0
            continue
        if now_ms - int(rec.get("tried") or 0) < MF_RETRY_MS:           # asked a moment ago and it did not come: not again yet
            out[coin] = "asked recently"
            continue
        due.append((int(rec.get("tried") or 0), coin, rows, last))
    for _, coin, rows, last in sorted(due):                              # the coins asked longest ago first, so the cap starves none
        if limited or yielded or sent >= max_requests:
            out[coin] = "rate limited" if limited else "budget" if yielded else "next round"
            continue
        p = _mf_path(coin)
        start, added, err = (last + 1) if last is not None else int(start_ms), 0, None
        for _ in range(20):
            if sent >= max_requests:
                break
            body = {"type": "fundingHistory", "coin": coin, "startTime": start}
            if not _mn_gate(body, pace, sleep, info is None):
                yielded, err = True, "budget"
                break
            sent += 1
            try:
                got = ask(body) or []
            except Exception as e:
                err = type(e).__name__
                if _is_429(e):
                    limited = True
                    err = "rate limited (429)"
                break
            fresh = [[int(x["time"]), float(x["fundingRate"])] for x in got if D.fnum(x.get("fundingRate")) is not None and x.get("time") is not None]
            rows += fresh
            added += len(fresh)
            if len(got) < MFUND_PAGE or not fresh:
                break
            start = fresh[-1][0] + 1
        if err == "budget" and not added:                 # not asked at all: nothing to record, it goes first next round
            out[coin] = "budget"
            continue
        missing = not rows and err is None
        rec = {"coin": coin, "rows": sorted({t: r for t, r in rows}.items()), "checked": now_ms, "missing": missing, "tried": now_ms}
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(p, json.dumps(rec))
        except OSError:
            pass
        out[coin] = err or ("not on mainnet" if missing else added)
    if limited:
        out["_backoff"] = f"rate limited: no mainnet funding read before {_iso(_mf_backoff(now_ms, hit=True))}"
    elif sent:
        _mf_backoff(now_ms, hit=False)
    return out


def _start_mf_refresh(coins, start_ms: int) -> None:
    with _MF_LOCK:
        if _MF_RUNNING["on"]:
            return
        _MF_RUNNING["on"] = True

    def run():
        try:
            refresh_mainnet_rates(coins, start_ms)
        except Exception as e:
            print("mainnet funding refresh failed:", type(e).__name__)
        finally:
            _MF_RUNNING["on"] = False
    threading.Thread(target=run, daemon=True, name="mainnet-funding").start()


# The same trades at mainnet's prices. Valuing today's positions at mainnet's price while their entries stay at the testnet's mixes two
# venues (2026-11-18: it read $1,800 worse, mostly from testnet prices that had been off at entry too). The fair comparison re-prices
# every step: the positions held at the reset at mainnet's price then, every fill since at mainnet's 1-minute close at its time, and what
# is held now at mainnet's mid now. Fees are unchanged (the same trades pay the same fee rate).
M1_DIR = "mainnet_1m"
_M1_RUNNING = {"on": False, "at": 0.0}


def _m1_path(coin: str) -> Path:
    return D.APP / "cache" / M1_DIR / (re.sub(r"[^A-Za-z0-9_.-]", "_", coin) + ".json")


class _Minutes(list):
    """Minute closes with .checked: the time (ms) up to which the last successful refresh read them, or None when not known."""
    checked: Optional[int] = None


def mainnet_minutes(coin: str) -> List[list]:
    """[[minute open ms, close], ...] sorted, from the cache, with .checked (see _Minutes)."""
    return _m1_read(coin)


def _m1_read(coin: str) -> "_Minutes":
    j = D.jload(_m1_path(coin))
    out = _Minutes(sorted([int(t), float(c)] for t, c in j.get("rows") or []))
    out.checked = int(j["checked"]) if D.fnum(j.get("checked")) else None
    return out


def refresh_mainnet_minutes(coins, start_ms: int, info=None, now_ms: Optional[int] = None, pace_s: Optional[float] = None,
                            max_requests: int = MF_ROUND_MAX, sleep=None) -> dict:
    """Mainnet 1-minute closes for each coin from its cached last minute (or start_ms) to now, a page of up to 5,000 minutes a read.
    Paced like the funding refresh, and under its 429 backoff (one budget: the same IP): see MF_PACE_S."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    ask = info or (lambda body: _info(body, False))
    pace = (MF_PACE_S if info is None else 0.0) if pace_s is None else float(pace_s)
    sleep = sleep or time.sleep
    out = {}
    until = _mf_backoff(now_ms)
    if now_ms < until:
        return {"_backoff": f"rate limited: no mainnet read before {_iso(until)}"}
    sent, limited, yielded = 0, False, False
    for coin in sorted(set(coins), key=lambda c: int(D.jload(_m1_path(c)).get("checked") or 0)):   # the longest unread first
        if limited or yielded or sent >= max_requests:
            out[coin] = "rate limited" if limited else "budget" if yielded else "next round"
            continue
        p = _m1_path(coin)
        was = D.jload(p)
        rows = {int(t): float(c) for t, c in was.get("rows") or []}
        start = (max(rows) + 60_000) if rows else int(start_ms)
        added, err = 0, None
        complete = False                                  # read up to now: only then does checked move
        while True:
            if start >= now_ms - 60_000:
                complete = True
                break
            if sent >= max_requests:
                break
            body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1m", "startTime": start, "endTime": now_ms}}
            if not _mn_gate(body, pace, sleep, info is None):
                yielded = True
                break
            sent += 1
            try:
                got = ask(body) or []
            except Exception as e:
                err = type(e).__name__
                if _is_429(e):
                    limited, err = True, "rate limited (429)"
                break
            fresh = {int(x["t"]): float(x["c"]) for x in got if D.fnum(x.get("c"))}
            if not fresh:
                complete = True
                break
            rows.update(fresh)
            added += len(fresh)
            nxt = max(fresh) + 60_000
            if nxt <= start or len(got) < 4_000:
                complete = True
                break
            start = nxt
        keep_from = int(start_ms) - 3_600_000
        rows = {t: c for t, c in rows.items() if t >= keep_from}
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            # checked: how far the minutes are known to reach (a read that failed part-way does not move it: the gap after it is unread,
            # not minutes without a trade)
            _write_atomic(p, json.dumps({"coin": coin, "rows": sorted(rows.items()), "checked": now_ms if (complete and not err) else was.get("checked")}))
        except OSError:
            pass
        out[coin] = err or added
    if limited:
        out["_backoff"] = f"rate limited: no mainnet read before {_iso(_mf_backoff(now_ms, hit=True))}"
    elif sent:
        _mf_backoff(now_ms, hit=False)
    return out


def _trade_mids(coins):
    return mainnet_mids(coins)


def _start_m1_refresh(coins, start_ms: int) -> None:
    with _MF_LOCK:
        if _M1_RUNNING["on"] or time.time() - _M1_RUNNING["at"] < 240:
            return
        _M1_RUNNING.update(on=True, at=time.time())

    def run():
        try:
            refresh_mainnet_minutes(coins, start_ms)
        except Exception as e:
            print("mainnet minute refresh failed:", type(e).__name__)
        finally:
            _M1_RUNNING["on"] = False
    threading.Thread(target=run, daemon=True, name="mainnet-minutes").start()


# Is a kept 1-minute close mainnet's price at a moment? When the minute file says how far its last refresh reached (checked), yes for any
# moment up to checked + M1_SLACK_MS: the last minute at or before it (Hyperliquid omits minutes without a trade on thin markets, so a gap
# there is no trade, not a missing price); a later moment is not covered yet. Without a checked time, a close more than M1_STALE_MS
# older than the moment is not used. Both exceed the refresh period (at most every 240 s), so a fill just after a refresh is still priced.
M1_SLACK_MS = 60_000
M1_STALE_MS = 420_000


def trades_at_mainnet(fills: List[dict], marks0: Dict[str, tuple], positions: Optional[List[dict]], track_ms: int,
                      minutes_of=None, mids: Optional[Dict[str, float]] = None, unmarked=()) -> dict:
    """Pure apart from minutes_of. Per coin, the trading P&L since the reset before fees, twice: at the testnet's prices (held at the reset at
    its saved mark, each fill at its price, held now at the mark now) and at mainnet's (the 1-minute close at or before each moment, held
    now at mids[coin]). A coin with any mainnet price missing, or not known at a moment it prices (past the minutes' last refresh, see
    M1_SLACK_MS), keeps its testnet figure and is named. Positions are signed sizes.
    unmarked: coins held at the reset whose price then was not saved. What they made since the reset cannot be told from their fills (the
    size held then would count as bought for nothing), so they are named in missing and carry no dollar figure in either total.
    positions None (they could not be read): nothing is worked out, since an empty list would read as everything sold (review)."""
    if positions is None:
        return {"ok": False, "error": "the open positions could not be read"}
    minutes_of = minutes_of or mainnet_minutes
    unmarked = {str(c) for c in unmarked or ()} - set(marks0 or {})
    q0 = {c: float(v[0]) for c, v in (marks0 or {}).items()}
    p0 = {c: float(v[1]) for c, v in (marks0 or {}).items()}
    now = {str(p["coin"]): (float(p["qty"]) * (1 if p.get("side") == "long" else -1), float(p["mark"]))
           for p in positions or [] if "spot" not in str(p.get("coin")) and D.fnum(p.get("qty")) and D.fnum(p.get("mark"))}
    by: Dict[str, list] = {}
    for f in fills or []:
        c = str(f.get("coin"))
        sz, px, t = D.fnum(f.get("sz")), D.fnum(f.get("px")), int(f.get("time") or 0)
        if sz and px and t >= track_ms and not c.startswith("@") and "/" not in c:
            by.setdefault(c, []).append((t, sz if f.get("side") == "B" else -sz, px))
    rows, missing = [], []
    for c in sorted(set(q0) | set(by) | set(now) | unmarked):
        if c in unmarked:
            missing.append(c)
            rows.append({"coin": c, "testnet": None, "mainnet": None, "fills": len(by.get(c, [])), "matched": False, "unmarked": True})
            continue
        fl = by.get(c, [])
        qn, mk = now.get(c, (0.0, 0.0))
        tn = qn * mk - q0.get(c, 0.0) * p0.get(c, 0.0) - sum(q * px for _, q, px in fl)
        mins = minutes_of(c)
        keys = [m[0] for m in mins]
        checked = getattr(mins, "checked", None)

        def at(t):
            i = bisect.bisect_right(keys, t - 60_000)        # the last minute that has closed by t
            if not i:
                return None
            if checked:                                    # the refresh reached t: the last minute at or before it, however far back
                return mins[i - 1][1] if t <= checked + M1_SLACK_MS else None
            return mins[i - 1][1] if t - keys[i - 1] <= M1_STALE_MS else None
        need = [at(t) for t, _, _ in fl] + ([at(track_ms)] if q0.get(c) else [])
        mid = (mids or {}).get(c) if qn else 0.0
        if any(x is None for x in need) or (qn and not mid):
            missing.append(c)
            rows.append({"coin": c, "testnet": tn, "mainnet": tn, "fills": len(fl), "matched": False})
            continue
        mn = qn * (mid or 0.0) - (q0.get(c, 0.0) * at(track_ms) if q0.get(c) else 0.0) - sum(q * at(t) for t, q, _ in fl)
        rows.append({"coin": c, "testnet": tn, "mainnet": mn, "fills": len(fl), "matched": True})
    priced = [r for r in rows if not r.get("unmarked")]
    return {"ok": True, "rows": sorted(priced, key=lambda r: -abs(r["mainnet"] - r["testnet"])) + [r for r in rows if r.get("unmarked")],
            "testnet": sum(r["testnet"] for r in priced), "mainnet": sum(r["mainnet"] for r in priced), "matched": sum(1 for r in rows if r["matched"]),
            "coins": len(rows), "missing": missing, "unmarked": sorted(unmarked)}


def funding_at_mainnet(payments: List[dict], rates_of=mainnet_rates) -> dict:
    """Pure apart from rates_of. Each testnet funding payment (userFunding: time, delta {coin, usdc, fundingRate}) re-priced at mainnet's
    rate for the same coin and hour. A payment with no mainnet rate for its hour, or a testnet rate of zero (nothing to scale), is kept at
    its testnet amount and counted as not matched, so the result is always the account's funding with every matched payment replaced."""
    cache: Dict[str, Dict[int, float]] = {}
    paid = matched_tn = matched_mn = 0.0
    n = hit = 0
    missing = set()
    last = 0
    for x in payments or []:
        d = x.get("delta") or {}
        coin, usdc, rate, t = str(d.get("coin")), D.fnum(d.get("usdc")), D.fnum(d.get("fundingRate")), int(x.get("time") or 0)
        if usdc is None:
            continue
        n += 1
        paid += usdc
        if coin not in cache:
            cache[coin] = rates_of(coin)
        mr = cache[coin].get(t // 3_600_000 * 3_600_000)
        if mr is None or not rate:
            missing.add(coin)
            continue
        hit += 1
        matched_tn += usdc
        matched_mn += usdc * mr / rate
        last = max(last, t)
    return {"testnet": paid, "at_mainnet": paid - matched_tn + matched_mn, "matched_testnet": matched_tn, "matched_mainnet": matched_mn,
            "payments": n, "matched": hit, "unmatched_coins": sorted(missing), "matched_to": _iso(last) if last else None}


# ------------------------------------------------------------------------------------------------ the full stack (HL_EDGE section 84)
# The owner, 2026-11-18: "the testnet balance should really add these figures [the legs carried in simulation] to the data on the
# dashboard so we are tracking what it would actually be like when we are live on mainnet". The stack holds more than the testnet account
# can: the HYPE hedge and the markets the testnet does not list or cannot fill are carried beside it on a paper book priced at mainnet
# (stack_testnet's shadow). Full stack = the account (real testnet fills) + those carried legs, both counted from the reset. The carried
# part is a simulation at mainnet prices and is never called money. Everything here reads; nothing a trading loop decides is touched.
SHADOW_COST_BP = 6.5        # what the paper shadow charged a fill whose line names no cost_bp: desk.execution TAKER_BP + SLIP_BP (lines carry no fee)
SPOT_COST_BP = 9.0          # hl_core_exec.PaperSpot's cost on the HYPE spot leg
HEDGE = "HYPE"
PILOT_ISOLATED = ("xyz:EUR", "xyz:JPY", "xyz:COPPER", "xyz:EWJ", "xyz:NATGAS", "xyz:TLT")   # mainnet.py, 2026-11-17: isolated-only, left out
SHADOW_BASE = "shadow_baseline.json"


def pilot_holds(coin: str, modes: Optional[dict] = None) -> tuple:
    """Would the mainnet pilot hold this carried leg? (yes or no, why not). It does not hold the HYPE hedge (the owner, 2026-11-17) and
    trades a builder market (xyz:...) only when it takes cross margin (mainnet.builder_markets). modes: mainnet's margin modes as
    stack_exec keeps them; without them the six isolated-only markets named in mainnet.py are the ones left out. The whole HYPE leg is
    counted as the hedge: the carry sleeve's own HYPE short cannot be told apart from it in the shadow's book."""
    c = str(coin or "").replace(" spot", "")
    if c == HEDGE:
        return False, "the HYPE hedge: the mainnet pilot does not hold it"
    if c.startswith("xyz:"):
        m = (modes or {}).get(c)
        if isinstance(m, dict) and m.get("mode"):
            if m.get("delisted"):
                return False, "delisted on mainnet"
            return (True, "") if m["mode"] == "cross" else (False, "isolated-margin builder market: the pilot leaves it out")
        return (False, "isolated-margin builder market: the pilot leaves it out") if c in PILOT_ISOLATED else (True, "")
    return True, ""


def _walk(q: float, avg: float, fills: List[tuple], cost_bp: float, closes: Optional[list] = None) -> tuple:
    """Average cost over (side, qty, px) fills from a starting position: (qty, average entry, realized, cost, traded value, fills).
    closes: when given, each position that went back to zero (or flipped) is appended as its P&L net of its cost: what it realized from
    its opening to its close, less the cost of every fill in it. Funding is not in it (the shadow keeps funding as one total), where the
    account's closed positions include theirs. A remainder below a billionth of the position is float dust and counts as flat."""
    realized = cost = vol = 0.0
    ep = 0.0                                                  # the open position's P&L so far: realized on its partial closes less its fills' cost
    for f in fills:                                           # (side, qty, px) or (side, qty, px, the fill's own cost in bp)
        side, qty, px = f[:3]
        c_fill = qty * px * (f[3] if len(f) > 3 and f[3] is not None else cost_bp) * 1e-4
        cost += c_fill
        vol += qty * px
        if abs(q) < 1e-12 or (q > 0) == (side > 0):
            avg = (abs(q) * avg + qty * px) / (abs(q) + qty)
            q += side * qty
            ep -= c_fill
            continue
        close, sgn, before = min(qty, abs(q)), (1 if q > 0 else -1), abs(q)
        realized += close * (px - avg) * sgn
        ep += close * (px - avg) * sgn - c_fill * close / qty
        q -= sgn * close
        if abs(q) <= 1e-9 * max(before, 1.0):
            q = 0.0
        if qty - close > 1e-12:                               # a flip: the rest opens the other side at this price
            q, avg = side * (qty - close), px
            if closes is not None:
                closes.append(ep)
            ep = -c_fill * (qty - close) / qty
        elif abs(q) < 1e-12:
            q = 0.0
            if closes is not None:
                closes.append(ep)
            ep = 0.0
    return q, avg, realized, cost, vol, len(fills)


def shadow_since(fills: List[dict], qty: Dict[str, float], px: Dict[str, float], since_ms: int, mids: Optional[Dict[str, float]] = None,
                 base: Optional[dict] = None, funding_paid: Optional[float] = None, funding_base: Optional[float] = None,
                 spot: Optional[dict] = None, spot_orders: Optional[List[dict]] = None, equity: Optional[float] = None,
                 modes: Optional[dict] = None, cost_bp: float = SHADOW_COST_BP, spot_cost_bp: float = SPOT_COST_BP) -> dict:
    """The carried legs' P&L since the reset at since_ms, market by market. Pure: everything it needs is passed in.

    fills: the shadow's fill lines (shadow_fills.jsonl: t, coin, side, filled, avg_px, ok). qty, px: what the shadow holds now and its
    last marks (shadow/paper_venue.json). mids: mainnet prices now, used before px. For each market: the cash its fills since the reset
    paid and received, less the shadow's cost on each, plus what it holds now at the current price, less what it held at the reset at
    the price then. That is kept as realized (average cost from the reset) and open, so it reads like the account's own rows.
    base: the shadow as it stood at the reset, when the reset saved it (desk.json testnet_baseline_shadow: {"runner", "positions": {coin: [qty,
    px]}, "equity", "funding_paid", "spot": [qty, px], "spot_net"}). Without it the positions at the reset are worked out from the fills
    before it; when that is not flat, each is counted from its last fill's price and the result is marked approximate.
    funding_paid / funding_base: the shadow's running funding total now and at the reset (it keeps no per-market figure, so funding is
    one line, not split by market). spot, spot_orders: the simulated HYPE spot leg ({"qty", "cash"}) and its trades ({"t" ms, "side",
    "qty", "px"}), on the same basis. equity: the shadow's own running P&L, used with base["equity"] to check the sum of the rows."""
    mids, base, notes, approx = mids or {}, base if isinstance(base, dict) else None, [], False
    mark = lambda c: D.fnum(mids.get(c)) or D.fnum((px or {}).get(c))
    priced = lambda c: "mainnet now" if D.fnum(mids.get(c)) else ("last mark" if D.fnum((px or {}).get(c)) else None)
    norm = []
    for f in fills or []:
        t, q, p = parse_ms(f.get("t")), D.fnum(f.get("filled")), D.fnum(f.get("avg_px"))
        if f.get("ok") is False or t is None or not q or not p or f.get("side") is None:
            continue
        norm.append((t, str(f.get("coin")), 1 if float(f["side"]) > 0 else -1, abs(q), p, D.fnum(f.get("cost_bp"))))
    norm.sort(key=lambda r: r[0])
    if base is not None and isinstance(base.get("positions"), dict):
        start = {}
        for c, v in base["positions"].items():
            try:
                if float(v[0]) and float(v[1]) > 0:
                    start[c] = (float(v[0]), float(v[1]))
            except (TypeError, ValueError, IndexError):
                continue
    else:
        was = {}
        for t, c, sd, q, p, _ in norm:
            if t < since_ms:
                was[c] = (was.get(c, (0.0, 0.0))[0] + sd * q, p)
        start = {c: v for c, v in was.items() if abs(v[0] * v[1]) >= EPS_USD}
        if start:
            approx = True
            notes.append(f"{len(start)} carried leg{'s were' if len(start) != 1 else ' was'} open at the reset and no price then was saved "
                         f"({', '.join(sorted(start)[:6])}): counted from the last fill before it")
    held_now = {c: float(q) for c, q in (qty or {}).items() if D.fnum(q)}
    rows, unreconciled = [], []
    for c in sorted(set(start) | {r[1] for r in norm if r[0] >= since_ms} | set(held_now)):
        sq, sp = start.get(c, (0.0, 0.0))
        shut: List[float] = []
        q, avg, realized, cost, vol, n = _walk(sq, sp, [(sd, fq, p, bp) for t, cc, sd, fq, p, bp in norm if cc == c and t >= since_ms], cost_bp, shut)
        held, m = held_now.get(c, 0.0), mark(c)
        if abs(held - q) * (m or avg or 0.0) >= EPS_USD:          # the fill lines do not explain what the shadow holds
            unreconciled.append(c)
            if abs(q) < 1e-12 or (q > 0) != (held > 0):
                avg = D.fnum((px or {}).get(c)) or m or 0.0     # counted from the shadow's own last mark: no open P&L is made up
        upnl = held * (m - avg) if (held and m and avg) else 0.0
        ok, why = pilot_holds(c, modes)
        rows.append({"coin": c, "side": ("long" if held > 0 else "short") if held else None, "qty": abs(held), "entry": avg if held else None,
                     "mark": m, "value": abs(held) * (m or 0.0), "upnl": upnl, "gross": realized, "cost": cost, "realized": realized - cost,
                     "volume": vol, "fills": n, "total": realized - cost + upnl, "carried": True, "kind": "perp", "pilot": ok, "pilot_why": why, "closes": shut,
                     "priced": priced(c)})
    if unreconciled:
        approx = True
        notes.append(f"the shadow's fill lines do not add up to what it holds in {', '.join(unreconciled[:6])}: the difference is counted from its last mark")

    spot_flat = None
    if spot and (D.fnum(spot.get("qty")) or spot_orders or (base or {}).get("spot")):
        m = mark(HEDGE)
        held = D.fnum(spot.get("qty"), 0.0) or 0.0
        orders = sorted((o for o in spot_orders or [] if o.get("t") is not None and o["t"] >= since_ms and D.fnum(o.get("qty"))), key=lambda o: o["t"])
        known = [D.fnum(o.get("px")) for o in orders]
        unpriced = sum(1 for k in known if not k)
        for i, k in enumerate(known):                           # a trade whose price the journal does not carry: the nearest one that it does
            if not k:
                known[i] = next((x for x in reversed(known[:i]) if x), None) or next((x for x in known[i + 1:] if x), None) or m
        trades = [(1 if float(o["side"]) > 0 else -1, abs(float(o["qty"])), float(k)) for o, k in zip(orders, known) if k]
        if unpriced:
            approx = True
            notes.append(f"{unpriced} HYPE spot trade{'s' if unpriced != 1 else ''} since the reset had no price in the journal: the nearest known price is used")
        bs = (base or {}).get("spot")
        if isinstance(bs, (list, tuple)) and len(bs) >= 2 and D.fnum(bs[0]) is not None:
            sq, sp = float(bs[0]), float(bs[1] or 0.0)
        else:
            sq = held - sum(sd * q for sd, q, _ in trades)       # what it must have held at the reset, from what it holds now
            sp = trades[0][2] if trades else (m or 0.0)
            if abs(sq) * (m or sp or 0.0) < EPS_USD:
                sq = 0.0
            else:
                approx = True
                notes.append(f"the HYPE spot leg held {sq:,.1f} HYPE at the reset and no price then was saved: counted from the first price after it")
        spot_flat = sq == 0.0
        shut = []
        q, avg, realized, cost, vol, n = _walk(sq, sp, trades, spot_cost_bp, shut)
        upnl = held * (m - avg) if (held and m and avg) else 0.0
        rows.append({"coin": HEDGE + " spot", "side": "long" if held > 0 else ("short" if held < 0 else None), "qty": abs(held), "entry": avg if held else None,
                     "mark": m, "value": abs(held) * (m or 0.0), "upnl": upnl, "gross": realized, "cost": cost, "realized": realized - cost,
                     "volume": vol, "fills": n, "total": realized - cost + upnl, "carried": True, "kind": "spot", "pilot": False, "closes": shut,
                     "pilot_why": pilot_holds(HEDGE)[1], "priced": priced(HEDGE)})

    fb = D.fnum((base or {}).get("funding_paid")) if base is not None and D.fnum((base or {}).get("funding_paid")) is not None else funding_base
    funding = -(float(funding_paid) - float(fb)) if (funding_paid is not None and fb is not None) else None
    # With the shadow's own P&L saved at the reset, its P&L since is known outright; what the rows do not explain is shown as one line.
    other = 0.0
    if base is not None and D.fnum(base.get("equity")) is not None and equity is not None:
        perp_now = float(equity) + sum(held_now.get(r["coin"], 0.0) * ((r["mark"] or 0.0) - (D.fnum((px or {}).get(r["coin"])) or r["mark"] or 0.0))
                                       for r in rows if r["kind"] == "perp")
        other += (perp_now - float(base["equity"])) - (sum(r["total"] for r in rows if r["kind"] == "perp") + (funding or 0.0))
    if base is not None and D.fnum(base.get("spot_net")) is not None and spot:
        m = mark(HEDGE)
        if m:
            net = (D.fnum(spot.get("qty"), 0.0) or 0.0) * m + (D.fnum(spot.get("cash"), 0.0) or 0.0)
            other += (net - float(base["spot_net"])) - sum(r["total"] for r in rows if r["kind"] == "spot")
    if abs(other) < 0.005:
        other = 0.0
    held_t = sum(r["total"] for r in rows if r["pilot"])
    not_held = sum(r["total"] for r in rows if not r["pilot"])
    unsplit = (funding or 0.0) + other
    return {"rows": sorted(rows, key=lambda r: -abs(r["total"])), "funding": funding, "other": other,
            "realized": sum(r["realized"] for r in rows) + unsplit, "open": sum(r["upnl"] for r in rows),
            "held": held_t, "not_held": not_held, "unsplit": unsplit, "total": held_t + not_held + unsplit,
            "flat_at_reset": not start, "spot_flat_at_reset": spot_flat, "from_baseline": base is not None,
            "approximate": approx, "notes": notes, "unreconciled": unreconciled}


def journal_spot_orders(path: Path, since_ms: int, n: Optional[int] = None) -> List[dict]:
    """The simulated HYPE spot leg's trades since since_ms, from the testnet copy's journal: each cycle lists its spot orders (side,
    qty) but not their price. The paper spot fills at the cycle's HYPE price, which is the mid on the HYPE perp order of the same
    cycle when there is one; a cycle without one leaves px None. Every cycle since since_ms is read (_read_since), not a tail: a
    4,000-line tail capped at 2 MB lost the start of a reset a few days old. n is accepted and ignored (older callers)."""
    out = []
    for j in _read_since(path, since_ms, lambda j: parse_ms(j.get("ran")), fields=("ran", "spot_orders", "orders", "fills")):
        so = [o for o in j.get("spot_orders") or [] if isinstance(o, dict) and o.get("ok") and D.fnum(o.get("qty"))]
        t = parse_ms(j.get("ran"))
        if not so or t is None or t < since_ms:
            continue
        hype = None
        for o, fl in zip(j.get("orders") or [], j.get("fills") or [{}] * len(j.get("orders") or [])):
            if isinstance(o, dict) and o.get("coin") == HEDGE:
                hype = D.fnum(o.get("mid")) or D.fnum((fl or {}).get("avg_px"))
                break
        out += [{"t": t, "side": int(o["side"]), "qty": float(o["qty"]), "px": hype} for o in so]
    return out


# Mainnet's mids for marking the simulated legs at the moment the page is built. One kept-alive connection (a new TLS handshake for every
# desk build, twice, cost about as much as the request), a short timeout so a slow answer never holds the desk, and a few seconds of cache
# so the desk, the reset control and the testnet page share one read.
MAINNET_HOST = "api.hyperliquid.xyz"
MIDS_TTL_S = 5.0
_MN_LOCK = threading.Lock()            # guards the kept connections and the single-flight table; never held across a network wait
_MN_CONN: Dict[str, object] = {}
_MIDS_CACHE: Dict[str, tuple] = {}     # dex -> (read at, mids or _MidsFailed: why the read failed)
_MIDS_FLIGHT: Dict[str, threading.Event] = {}


class _MidsFailed(str):
    """A failed mids read as kept: its message. Each caller is raised its own OSError from it (one exception object raised in several
    threads at once shares, and keeps growing, one traceback)."""


def _mn_post(body: dict, timeout: float = 4.0):
    """POST one info request to mainnet on the kept connection; a connection the server closed is opened again, once. The connection is
    taken out of the pool for the request and put back after it, so a slow answer never holds another caller at the lock (2026-11-18
    review): a second request at the same moment opens its own connection."""
    import http.client
    import ssl
    data = json.dumps(body).encode()
    for attempt in (0, 1):
        with _MN_LOCK:
            c = _MN_CONN.pop("c", None)
        if c is None:
            c = http.client.HTTPSConnection(MAINNET_HOST, timeout=timeout, context=ssl.create_default_context())
        try:
            c.request("POST", "/info", data, {"Content-Type": "application/json"})
            r = c.getresponse()
            raw = r.read()
            if r.status != 200:
                raise OSError(f"HTTP {r.status}")
            out = json.loads(raw)
        except Exception:
            try:
                c.close()
            except Exception:
                pass
            if attempt:
                raise
            continue
        with _MN_LOCK:
            if "c" in _MN_CONN:                            # another caller put one back meanwhile: keep one
                try:
                    c.close()
                except Exception:
                    pass
            else:
                _MN_CONN["c"] = c
        return out


class Mids(dict):
    """Mids by market; .errors names what could not be read (an empty list when everything was)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.errors: List[str] = []


def mainnet_mids(coins) -> Mids:
    """Mainnet's mids for these markets: Hyperliquid's own and, when one is asked for, the xyz builder dex's. Public reads. Raises when
    the main read fails (no mainnet price at all); a failed builder-dex read is recorded in .errors, and those markets are left out."""

    def dex(name: str) -> Dict[str, float]:
        # Single flight: one caller reads, the others at the same moment wait for its answer. A failed read is kept for the same few
        # seconds as an answer, so a mainnet that is down is asked once per MIDS_TTL_S, not by every desk build (2026-11-18 review).
        while True:
            with _MN_LOCK:
                hit = _MIDS_CACHE.get(name)
                if hit and time.time() - hit[0] < MIDS_TTL_S:
                    if isinstance(hit[1], _MidsFailed):
                        raise OSError(str(hit[1]))
                    return hit[1]
                ev = _MIDS_FLIGHT.get(name)
                lead = ev is None
                if lead:
                    ev = _MIDS_FLIGHT[name] = threading.Event()
            if not lead:
                if not ev.wait(15):                            # the reader is stuck past its own timeouts: stop waiting on it
                    with _MN_LOCK:
                        if _MIDS_FLIGHT.get(name) is ev:
                            _MIDS_FLIGHT.pop(name, None)
                continue                                       # its answer (or failure) is in the cache now
            try:
                got = {k: float(v) for k, v in (_mn_post({"type": "allMids", **({"dex": name} if name else {})}) or {}).items() if D.fnum(v)}
                rec = (time.time(), got)
            except Exception as e:
                rec = (time.time(), _MidsFailed(f"{type(e).__name__}: {str(e)[:160]}"))
            with _MN_LOCK:
                _MIDS_CACHE[name] = rec
                _MIDS_FLIGHT.pop(name, None)
            ev.set()
            if isinstance(rec[1], _MidsFailed):
                raise OSError(str(rec[1]))
            return rec[1]
    out, allm = Mids(), dict(dex(""))
    if any(str(c).startswith("xyz:") for c in coins):
        try:
            allm.update({k: v for k, v in dex("xyz").items() if k.startswith("xyz:")})
        except Exception as e:
            out.errors.append(f"the xyz builder markets' mainnet prices could not be read ({type(e).__name__})")
    out.update({c: allm[c] for c in coins if c in allm})
    return out


def account_at_mainnet(A: dict, mids_fn=None) -> dict:
    """The testnet account's open positions valued at mainnet's prices now instead of the testnet's marks (owner, 2026-11-18: "check the
    testnet data is showing the mainnet prices properly"). The testnet marks its positions at its own prices, and on thin testnet markets
    those drift from mainnet's. Per position: its open P&L since the reset plus its size times (mainnet mid - testnet mark), signed by
    side. A market mainnet does not list keeps its testnet figure and is named. Reads mainnet's public mids only (cached 20 s)."""
    if A.get("ok") and A.get("open") is None:
        return {"ok": False, "error": "the open positions could not be read"}
    rows = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin")) and D.fnum(p.get("mark")) and D.fnum(p.get("qty"))]
    if not A.get("ok") or not rows:
        return {"ok": False, "error": "no open positions to price"}
    try:
        mids = (mids_fn or mainnet_mids)([str(p["coin"]) for p in rows])
    except Exception as e:
        return {"ok": False, "error": f"mainnet prices could not be read ({type(e).__name__})"}
    out, missing = [], []
    for p in rows:
        c, mark, qty, up = str(p["coin"]), float(p["mark"]), float(p["qty"]), D.fnum(p.get("upnl"), 0.0) or 0.0
        mn = D.fnum(mids.get(c))
        sgn = 1.0 if p.get("side") == "long" else -1.0
        if not mn:
            missing.append(c)
            out.append({"coin": c, "side": p.get("side"), "testnet": mark, "mainnet": None, "gap_bp": None, "upnl": up, "upnl_at_mainnet": up})
            continue
        out.append({"coin": c, "side": p.get("side"), "testnet": mark, "mainnet": mn, "gap_bp": (mark / mn - 1) * 1e4, "upnl": up,
                    "upnl_at_mainnet": up + sgn * qty * (mn - mark)})
    gaps = sorted(abs(r["gap_bp"]) for r in out if r["gap_bp"] is not None)
    return {"ok": True, "at": D.iso_now(), "rows": sorted(out, key=lambda r: -abs(r["upnl_at_mainnet"] - r["upnl"])),
            "open": sum(r["upnl"] for r in out), "open_at_mainnet": sum(r["upnl_at_mainnet"] for r in out),
            "median_gap_bp": gaps[len(gaps) // 2] if gaps else None, "max_gap_bp": gaps[-1] if gaps else None,
            "not_on_mainnet": missing, "errors": list(getattr(mids, "errors", []) or [])}


class ShadowUnavailable(RuntimeError):
    """The simulated legs' files cannot be read: they are not available, never zero."""


def _shadow_files() -> tuple:
    """(runner, its testnet folder, paper_venue, paper_spot) for the running testnet copy, read strictly. Raises ShadowUnavailable with
    the reason when the copy, its venue or (while it holds the HYPE hedge) its spot leg cannot be read. A missing or half-written
    paper_spot.json used to read as {} and the hedge's spot leg (thousands of dollars on the real book) silently vanished."""
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
    if not tn:
        raise ShadowUnavailable("no testnet copy is running")
    base_dir = D.runner_dir(tn) / D.TESTNET_SUB
    v, ve = _read_state(base_dir / "shadow" / "paper_venue.json")
    if v is None:
        raise ShadowUnavailable("the testnet copy has no simulated legs on file (shadow/paper_venue.json is missing)" if ve == "missing" else
                                f"the simulated legs' book (shadow/paper_venue.json) {ve}: the simulated legs are not available until it can be read")
    hedged = abs(D.fnum((v.get("qty") or {}).get(HEDGE), 0.0) or 0.0) > 0
    sp, se = _read_state(base_dir / "shadow" / "paper_spot.json")
    if sp is None and (hedged or se != "missing"):
        raise ShadowUnavailable(f"the HYPE hedge's spot leg (shadow/paper_spot.json) {'is missing' if se == 'missing' else se}: the simulated legs "
                                f"are not available until it can be read")
    if sp is not None and hedged and D.fnum(sp.get("qty")) is None:
        raise ShadowUnavailable("the HYPE hedge's spot leg (shadow/paper_spot.json) holds no quantity: the simulated legs are not available until it does")
    return tn, base_dir, v, sp or {}


# ----------------------------------------------------------------------------------------- the carried curve before it was recorded
# The carried figure is logged once a minute from when the app first sees a reset's simulated legs (shadow_view). After the reset of
# 2026-11-18 02:11:30 that was three hours later, so the full-stack line had nothing to draw from 02:11 to 05:25 (owner: "the data still
# doesn't match"). The stretch is rebuilt once from the shadow's own fills and mainnet's 5-minute candles, written to CARRIED_BACKFILL
# and drawn as such: the figure the desk would have logged then, priced at each 5-minute close instead of the mid at that minute.

CARRIED_BACKFILL = "carried_backfill.json"
BACKFILL_STEP_MS = 300_000
_BACKFILL_RUNNING: Dict[str, bool] = {}
_BACKFILL_LOCK = threading.Lock()
BACKFILL_TRIES = 3                   # a rebuild that gets no prices or fails is tried again, at most this many times per baseline
BACKFILL_RETRY_MS = 30 * 60_000      # and no sooner than this after the last try


def _price_at(candles: Dict[str, List[list]], coin: str, t: int) -> Optional[float]:
    """The last 5-minute close at or before t ([[close time ms, close], ...] sorted); before the first close, that candle's open."""
    rows = candles.get(coin) or []
    if not rows:
        return None
    i = bisect.bisect_right([r[0] for r in rows], t)
    if i:
        return rows[i - 1][1]
    return rows[0][2] if len(rows[0]) > 2 else None


def carried_path(fills: List[dict], base: dict, spot_orders: List[dict], since_ms: int, times: List[int],
                 candles: Dict[str, List[list]], modes: Optional[dict] = None) -> List[list]:
    """Pure. [[t, carried P&L since the reset at t], ...] for each t in times, by shadow_since itself on the fills up to t, what they
    leave held, and the 5-minute closes at t: the same counting as the live figure. Funding is left out (the shadow keeps no history
    of it); carried_backfill adds it in step with the first recorded point. A time where a held leg has no price is skipped."""
    b = {k: v for k, v in (base or {}).items() if k not in ("equity", "spot_net")}   # their checks need the shadow's cash then, not kept
    start = {c: float(v[0]) for c, v in (b.get("positions") or {}).items() if isinstance(v, (list, tuple)) and v and D.fnum(v[0])}
    bs = b.get("spot")
    spot0 = float(bs[0]) if isinstance(bs, (list, tuple)) and bs and D.fnum(bs[0]) is not None else 0.0
    norm = []
    for f in fills or []:
        t, q = parse_ms(f.get("t")), D.fnum(f.get("filled"))
        if f.get("ok") is False or t is None or not q or not D.fnum(f.get("avg_px")) or f.get("side") is None:
            continue
        norm.append((t, f))
    norm.sort(key=lambda x: x[0])
    out = []
    for t in times:
        upto = [f for tt, f in norm if tt <= t]
        held = dict(start)
        for f in upto:
            if parse_ms(f["t"]) >= since_ms:
                c = str(f["coin"])
                held[c] = held.get(c, 0.0) + (1 if float(f["side"]) > 0 else -1) * abs(float(f["filled"]))
        held = {c: q for c, q in held.items() if abs(q) > 1e-12}
        so = [o for o in spot_orders or [] if o.get("t") is not None and o["t"] <= t]
        sq = spot0 + sum((1 if float(o["side"]) > 0 else -1) * abs(float(o["qty"])) for o in so if o["t"] >= since_ms and D.fnum(o.get("qty")))
        coins = set(held) | ({HEDGE} if abs(sq) > 1e-12 else set())
        mids = {c: _price_at(candles, c, t) for c in coins | {HEDGE}}
        if any(not mids.get(c) for c in coins):
            continue
        S = shadow_since(upto, held, {}, since_ms, mids=mids, base=b, spot={"qty": sq} if (sq or so or bs) else None, spot_orders=so, modes=modes)
        out.append([t, S["total"] - (S.get("funding") or 0.0)])
    return out


def _candles(coins, start_ms: int, end_ms: int, info=None) -> Dict[str, List[list]]:
    """Mainnet 5-minute candles: {coin: [[close time, close, open], ...]}. A coin that cannot be read is left out."""
    out = {}
    for c in sorted(coins):
        try:
            rows = (info or (lambda body: _info(body, False)))({"type": "candleSnapshot", "req": {"coin": c, "interval": "5m",
                                                                "startTime": int(start_ms) - BACKFILL_STEP_MS, "endTime": int(end_ms)}}) or []
            out[c] = sorted([int(r["T"]), float(r["c"]), float(r["o"])] for r in rows if D.fnum(r.get("c")))
        except Exception:
            continue
    return out


def carried_backfill(key: str, fills, base: dict, spot_orders, since_ms: int, first_t: int, first_x: float, modes=None, info=None) -> dict:
    """The carried curve from the reset to its first recorded point, rebuilt (carried_path) and written to CARRIED_BACKFILL for this
    baseline key. What the rebuild does not have (funding, and mid against close) is the gap between it and the first recorded figure at
    that time; it is spread evenly from zero at the reset to that gap, so the line meets the recorded one without a step, and said so."""
    times = list(range(since_ms + BACKFILL_STEP_MS, first_t, BACKFILL_STEP_MS)) + [first_t]
    coins = {str(f.get("coin")) for f in fills or []} | set((base or {}).get("positions") or {}) | {HEDGE}
    pts = carried_path(fills, base, spot_orders, since_ms, times, _candles(coins, since_ms, first_t, info), modes)
    rec = {"key": key, "since": since_ms, "until": first_t, "made": D.iso_now(), "points": [], "gap": None,
           "how": "rebuilt from the shadow's fills and mainnet 5-minute closes; funding spread evenly to meet the first recorded point"}
    if pts and pts[-1][0] == first_t:
        gap = first_x - pts[-1][1]
        span = max(1, first_t - since_ms)
        rec["gap"] = gap
        rec["points"] = [[since_ms, 0.0]] + [[t, x + gap * (t - since_ms) / span] for t, x in pts[:-1]]
    else:                                                     # no prices (a network blip, a rate limit): a try, not a result
        rec["why"] = "no price for a held leg at the first recorded point" if pts else "no prices could be read"
    _backfill_note_try(key, rec)
    return rec


def _backfill_note_try(key: str, rec: Optional[dict] = None) -> None:
    """Writes the result, or counts a try that found nothing, so _backfill_due can wait and stop after BACKFILL_TRIES."""
    old = D.jload(D.APP / CARRIED_BACKFILL)
    tries = (int(old.get("tries") or 0) if old.get("key") == key else 0) + 1
    out = dict(rec or {"key": key, "points": [], "why": "the rebuild failed"})
    out.update(key=key, tries=tries, tried_ms=int(time.time() * 1000))
    _write_atomic(D.APP / CARRIED_BACKFILL, json.dumps(out))


def _backfill_due(key: str) -> bool:
    """A rebuild for this key: none kept with points, fewer than BACKFILL_TRIES tries, the last over BACKFILL_RETRY_MS ago, none running."""
    if _BACKFILL_RUNNING.get(key):
        return False
    rec = D.jload(D.APP / CARRIED_BACKFILL)
    if rec.get("key") != key:
        return True
    if rec.get("points"):
        return False
    return int(rec.get("tries") or 0) < BACKFILL_TRIES and time.time() * 1000 - int(rec.get("tried_ms") or 0) >= BACKFILL_RETRY_MS


def _backfill_points(key: str) -> List[list]:
    rec = D.jload(D.APP / CARRIED_BACKFILL)
    return [list(p) for p in rec.get("points") or []] if rec.get("key") == key else []


def _start_backfill(key: str, *args) -> None:
    """carried_backfill for a baseline key when _backfill_due, off the request path (35 candle reads take a few seconds)."""
    with _BACKFILL_LOCK:
        if not _backfill_due(key):
            return
        _BACKFILL_RUNNING[key] = True

    def run():
        try:
            carried_backfill(key, *args)
        except Exception as e:                                # the line just starts where recording began, as before; tried again later
            print("carried backfill failed:", type(e).__name__)
            try:
                _backfill_note_try(key)
            except Exception:
                pass
        finally:
            _BACKFILL_RUNNING.pop(key, None)
    threading.Thread(target=run, daemon=True, name="carried-backfill").start()


GEAR_MAX = 5.0             # stack_testnet.GEAR_MAX


def _gear_file() -> float:
    """state/testnet/gear.txt by stack_testnet.gear()'s rule: 1 to GEAR_MAX, anything else 1."""
    g = D.fnum((D.text(D.TESTNET / "gear.txt") or "").strip())
    return g if g is not None and 1.0 <= g <= GEAR_MAX else 1.0


def gear_since(since_ms: int, use_saved: bool = True) -> dict:
    """The gear the account's real legs were traded at from since_ms to now, from the loop's own passes (state/testnet/loop.log, one line
    a pass: "<time> {json}", the gear in its "testnet" part). {"gear": the gear of the last pass (what the positions held now were sized
    at), "at_reset": the gear in force at since_ms, "changed": whether it differed in any pass since, "values"}. Before any pass: the gear
    saved with the reset, else gear.txt."""
    def t_of(b: bytes):
        return parse_ms(b.split(b" ", 1)[0].decode("ascii", "replace"))
    before, after = None, []
    for ln in _read_since(D.TESTNET / "loop.log", since_ms - 6 * 3_600_000, t_of, raw=True):
        ts, _, body = ln.partition(b" ")
        try:
            g = D.fnum(((json.loads(body) or {}).get("testnet") or {}).get("gear"))
        except ValueError:
            continue
        t = t_of(ln)
        if g is None or t is None:
            continue
        if t < since_ms:
            before = g
        else:
            after.append(g)
    saved = D.fnum(_jload_cached(D.APP / "desk.json").get("testnet_baseline_gear")) if use_saved else None
    g0 = before if before is not None else saved if saved is not None else (after[0] if after else _gear_file())
    vals = [g0] + after
    return {"gear": vals[-1], "at_reset": g0, "changed": len(set(vals)) > 1, "values": sorted(set(vals))}


_SCALED = ("qty", "value", "upnl", "gross", "cost", "realized", "volume", "total")


def _scale_shadow(S: dict, g: float) -> dict:
    """The simulated legs at g times their size: the shadow trades the stack's base size (stack_testnet: "the paper shadow legs are not
    geared"), the account's real legs gear times it. Every dollar figure and quantity scales; prices do not."""
    if g == 1.0:
        return S
    out = dict(S)
    out["rows"] = [{**r, **{k: (r[k] * g if isinstance(r.get(k), (int, float)) else r.get(k)) for k in _SCALED},
                    "closes": [x * g for x in r.get("closes") or []]} for r in S["rows"]]
    for k in ("funding", "other", "realized", "open", "held", "not_held", "unsplit", "total"):
        if isinstance(S.get(k), (int, float)):
            out[k] = S[k] * g
    return out


def shadow_baseline_now(mids: Optional[Dict[str, float]] = None, now_ms: Optional[int] = None) -> dict:
    """For the reset control (controls.py): exactly the keys to merge into state/app/desk.json so that the simulated legs count from the
    reset exactly, with no reconstruction: {"testnet_baseline_shadow": {...}, "testnet_baseline_shadow_note": "..."}. reset_record()
    calls it and is what the control should use; call this alone only to save the simulated legs for a reset already made at this instant.

    Pure apart from reading the testnet copy's files. mids: mainnet prices at the reset (mainnet_mids); each position is valued at its
    mid and the book's equity moved from the shadow's last marks to the mids by the same amounts, so the baseline is one instant. Without
    a mid a position stays at the shadow's last mark and the note says so. "runner" is checked against the running copy when the
    baseline is read: a baseline from another runner is not used. Raises ShadowUnavailable when the files cannot be read (no baseline
    is better than a wrong one: the caller writes testnet_baseline_shadow None with the reason)."""
    tn, _, v, sp = _shadow_files()
    mids = mids or {}
    vpx = {c: D.fnum(x) for c, x in (v.get("px") or {}).items()}
    qty = {c: float(q) for c, q in (v.get("qty") or {}).items() if D.fnum(q)}
    at = {c: D.fnum(mids.get(c)) or vpx.get(c) for c in set(qty) | {HEDGE}}
    old = sorted(c for c in qty if not D.fnum(mids.get(c)))
    eq = D.fnum(v.get("equity"))
    if eq is not None:
        eq += sum(q * (at[c] - vpx[c]) for c, q in qty.items() if at.get(c) and vpx.get(c))
    sq, cash, hype = D.fnum(sp.get("qty"), 0.0) or 0.0, D.fnum(sp.get("cash"), 0.0) or 0.0, at.get(HEDGE)
    when = int(now_ms if now_ms is not None else time.time() * 1000)
    base = {"at": _iso(when), "runner": tn, "equity": eq, "funding_paid": D.fnum(v.get("funding_paid"), 0.0),
            "positions": {c: [q, at[c]] for c, q in qty.items() if at.get(c)}, "spot": [sq, hype],
            "spot_net": (sq * hype + cash) if hype else None, "priced": "mainnet mids" if not old else "the shadow's last marks for " + ", ".join(old)}
    note = (f"The simulated legs of {tn} as they stood at the reset, {_iso(when)}: the paper perp book's equity and funding total, each "
            f"position {'at mainnet mids read then' if not old else 'at mainnet mids read then, except ' + ', '.join(old[:6]) + ' at the shadow' + chr(39) + 's last marks'}, "
            f"and the HYPE spot leg ({sq:,.2f} HYPE, value {base['spot_net'] if base['spot_net'] is not None else 'unknown'}). Exact at that instant: "
            f"nothing is reconstructed from fills.")
    return {"testnet_baseline_shadow": base, "testnet_baseline_shadow_note": note}


def _lineage(tn: str, since_ms: int) -> List[str]:
    """The runner now followed, then each runner whose testnet folder handed the account (and its shadow book) over to it after the reset,
    newest first: the carried legs are one book through a runner switch (stack_testnet.handover copies the shadow), so the reset's baseline,
    its funding record and its curve stay valid across it (2026-11-19: switching to stack_max dropped them and the carried figure jumped
    from -$614 to +$1,419)."""
    out, cur = [tn], tn
    for _ in range(8):
        h = D.jload(D.EXEC / cur / D.TESTNET_SUB / "handover.json")
        frm, t = str(h.get("from") or ""), parse_ms(h.get("t"))
        if not frm or frm in out or not t or t < since_ms:
            break
        out.append(frm)
        cur = frm
    return out


def lineage_spot_orders(lineage: List[str], since_ms: int, root: Optional[Path] = None) -> List[dict]:
    """The HYPE spot leg's trades since the reset across a runner switch: each runner's own journal for the hours it held the account
    (from the reset or its predecessor's handover, to its own handover to the next). Until 2026-11-20 only the current runner's journal was
    read, so the spot trades stack_combo made before handing over to stack_max were missing and about -$5,400 of the spot's loss showed as
    "carried, not split by market" while the HYPE spot line read -$1,400 (the hedge looked +$5,244 when it was about flat)."""
    root = D.EXEC if root is None else Path(root)
    bounds, out = {}, []
    for newer, older in zip(lineage[:-1], lineage[1:]):         # lineage is newest first; newer took over from older at its handover time
        t = parse_ms(D.jload(root / newer / D.TESTNET_SUB / "handover.json").get("t"))
        if t:
            bounds[older] = t
    for i, r in enumerate(lineage):
        start = since_ms if i == len(lineage) - 1 else bounds.get(lineage[i + 1], since_ms)
        end = bounds.get(r)
        out += [o for o in journal_spot_orders(root / r / D.TESTNET_SUB / "journal.jsonl", start)
                if o["t"] >= start and (end is None or o["t"] < end)]
    return sorted(out, key=lambda o: o["t"])


def _shadow_baseline(desk: dict, tn: str, lineage: Optional[List[str]] = None) -> tuple:
    """(the saved baseline for the running copy or None, a note when one was saved for another runner). The spec's key is
    testnet_baseline_shadow; testnet_shadow_baseline (the name first used) is still read."""
    raw = desk.get("testnet_baseline_shadow")
    if not isinstance(raw, dict):
        raw = desk.get("testnet_shadow_baseline")
    if not isinstance(raw, dict):
        return None, None
    if raw.get("runner") == tn or (lineage and raw.get("runner") in lineage):
        return raw, None
    return None, (f"the simulated legs' baseline saved with this reset is {'for ' + str(raw.get('runner')) if raw.get('runner') else 'not marked with its runner'}, "
                  f"not {tn}: it is not used, and the legs are counted from their fills")


SHADOW_HISTORY_MS = 14 * 86_400_000      # the fills read before the reset, to work out what was held then when no baseline was saved


def shadow_view(mids_fn=None) -> dict:
    """The legs the running stack carries beside the testnet account, counted from the reset (shadow_since), read from the testnet
    copy's own files and put on the account's gear. Its figure (at the stack's base size) is logged once a minute like the account's
    equity, so a curve can be drawn from here on, but only when every held leg was priced at mainnet just now: a figure on old marks is
    shown as such and never becomes a point of the curve. Not available (ok False, with the reason) when a file cannot be read or the
    gear changed since the reset. Cached 20 s."""
    def build():
        try:
            tn, base_dir, v, spot = _shadow_files()
        except ShadowUnavailable as e:
            return {"ok": False, "error": str(e)}
        reset = track_reset(True)
        since_ms, now_ms = int(reset["ms"] or 0), int(time.time() * 1000)
        vqty, vpx = v.get("qty") or {}, {c: D.fnum(p) for c, p in (v.get("px") or {}).items()}
        fills = _read_since(base_dir / "shadow_fills.jsonl", since_ms - SHADOW_HISTORY_MS, lambda j: parse_ms(j.get("t")))
        coins = sorted(set(vqty) | {str(f.get("coin")) for f in fills} | {HEDGE})
        errors: List[str] = []
        try:
            mids = (mids_fn or mainnet_mids)(coins) or {}
            errors += list(getattr(mids, "errors", None) or [])
        except Exception as e:
            mids = {}
            errors.append(f"mainnet prices could not be read ({type(e).__name__})")
        held = {c for c, q in vqty.items() if D.fnum(q)} | ({HEDGE} if D.fnum(spot.get("qty")) else set())
        stale = sorted(c for c in held if not D.fnum(mids.get(c)))
        vm = D.mtime(base_dir / "shadow" / "paper_venue.json")
        marked_at = _iso(int(vm * 1000)) if vm else None
        priced = ("mainnet prices read just now" if not stale else "the shadow's last marks" if len(stale) == len(held)
                  else f"mainnet prices read just now; {len(stale)} leg{'s' if len(stale) != 1 else ''} at the shadow's last marks")
        desk = _jload_cached(D.APP / "desk.json")
        lineage = _lineage(tn, since_ms)
        base, bnote = _shadow_baseline(desk, tn, lineage) if reset["explicit"] else (None, None)     # the reset's own record, only at the reset's own time
        fpaid = D.fnum(v.get("funding_paid"), 0.0) or 0.0
        fbase, fnote, funding_from = None, None, since_ms
        if base is None or D.fnum(base.get("funding_paid")) is None:
            # The shadow keeps one running funding total and no history. The first time this reset is seen the total is written down;
            # funding counts from then, so the hours between the reset and that moment are missing from the carried figure.
            rec = D.jload(D.APP / SHADOW_BASE)
            if rec.get("since") != reset["since"] or rec.get("runner") not in lineage or D.fnum(rec.get("funding_paid")) is None:
                rec = {"since": reset["since"], "runner": tn, "at": D.iso_now(), "funding_paid": fpaid}
                try:
                    _write_atomic(D.APP / SHADOW_BASE, json.dumps(rec))
                except OSError:
                    pass
            fbase = float(rec["funding_paid"])
            at_ms = parse_ms(rec.get("at")) or now_ms
            funding_from = max(at_ms, since_ms)
            if at_ms - since_ms > 120_000:
                fnote = f"funding on the carried legs is counted from {_iso(at_ms)}, when it was first recorded: what they paid or earned between the reset and then is not in the figure"
        S = shadow_since(fills, vqty, vpx, since_ms, mids=mids, base=base, funding_paid=fpaid, funding_base=fbase,
                         spot=spot, spot_orders=lineage_spot_orders(lineage, since_ms) if len(lineage) > 1 else journal_spot_orders(base_dir / "journal.jsonl", since_ms),
                         equity=D.fnum(v.get("equity")), modes=D.jload(D.EXEC / "margin_modes.json").get("markets") or {})
        for n, cond in ((bnote, bnote), (fnote, fnote), ("the shadow's fill file is longer than this reads at once: the oldest fills were left out",
                                                          getattr(fills, "truncated", False))):
            if cond:
                S["notes"].append(n)
                S["approximate"] = True
        S["notes"] += errors
        marked = D.jload(base_dir / "no_book.json")
        for r in S["rows"]:                                    # why the leg is carried, as far as the copy's own files say; the page adds the rest
            c = r["coin"].replace(" spot", "")
            r["why"] = ("the hedge, simulated by design" if c == HEDGE else "isolated margin only: kept simulated" if (c.startswith("xyz:") and not r["pilot"])
                        else "an order of its found no one to trade with on the testnet" if c in marked else None)
        # the curve's points are carried figures counted from this baseline: keyed by it, so a corrected or new baseline never draws
        # on points counted from an old one (2026-11-18: points from before the baseline's correction drew a +$480 spike)
        key = "sh:" + lineage[-1] + (("@" + hashlib.sha1(json.dumps(base, sort_keys=True, default=str).encode()).hexdigest()[:10]) if base else "")
        if not stale:                                          # every held leg at a price read just now: a point of the curve
            log_equity(key, now_ms, S["total"], allow_zero=True)
        G = gear_since(since_ms)
        if G["changed"]:
            return {"ok": False, "gear": G, "error": (f"the gear changed since the reset ({' → '.join(f'{g:g}x' for g in G['values'])}). The simulated legs "
                    f"would have to be scaled by the gear in force in each hour they were held, and the shadow keeps no hourly record of its value "
                    f"to do it exactly, so the full stack is not shown for this reset. Reset the count to see it again; Account only is unaffected")}
        g = float(G["gear"])
        S = _scale_shadow(S, g)
        lr = D.jload(base_dir / "last_run.json")          # the copy's own margin model for the whole book, the legs it carries included
        logged = [r for r in equity_log(key) if r[0] >= since_ms]
        filled: List[list] = []
        if base is not None and logged and logged[0][0] - since_ms > 600_000:
            filled = [p for p in _backfill_points(key) if since_ms <= p[0] < logged[0][0]]
            if not filled and _backfill_due(key):
                _start_backfill(key, list(fills), base, journal_spot_orders(base_dir / "journal.jsonl", since_ms), since_ms,
                                logged[0][0], logged[0][1], D.jload(D.EXEC / "margin_modes.json").get("markets") or {})
        S.update(ok=True, at=D.iso_now(), runner=tn, since=reset["since"], priced=priced, stale=stale, marked_at=marked_at if stale else None,
                 margin_use=D.fnum(lr.get("margin_use")), margin_at=lr.get("ran"), funding_from=funding_from,
                 margin_trigger=D.fnum(lr.get("margin_trigger")) or D.MODEL_MARGIN_TRIGGER,
                 gear=g, funded_at=v.get("funded_at"), cumulative=D.fnum(v.get("equity")),
                 readings=[[t, x * g] for t, x in filled + logged], rebuilt_until=_iso(logged[0][0]) if filled else None)
        return S
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
    try:
        sh = D.runner_dir(tn) / D.TESTNET_SUB / "shadow" if tn else D.APP
    except Exception:
        sh = D.APP
    return D.CACHE.get("desk:shadow", 20, build, watch=[D.APP / "desk.json", sh / "paper_venue.json", sh / "paper_spot.json"])


def _at(points: List[list], t: int, keys: Optional[List[int]] = None) -> Optional[float]:
    """The value of a curve at t: between the two points around it, never beyond its ends. keys: the points' times, when the caller
    asks many times of one curve (bisect, not a scan)."""
    if not points or t < points[0][0] or t > points[-1][0]:
        return None
    ks = keys if keys is not None else [p[0] for p in points]
    i = bisect.bisect_right(ks, t)
    lo = points[i - 1]
    if i >= len(points) or lo[0] == t:
        return lo[1]
    hi = points[i]
    return lo[1] + (hi[1] - lo[1]) * (t - lo[0]) / (hi[0] - lo[0]) if hi[0] > lo[0] else lo[1]


def _at_many(points: List[list], ts: List[int]) -> List[Optional[float]]:
    """_at for sorted times ts, in one pass over both (two pointers): linear, where one _at per time was quadratic (5.7 s a desk build
    at a week of minute readings, 2026-11-18 review)."""
    out, j, n = [], 0, len(points)
    for t in ts:
        if not n or t < points[0][0] or t > points[-1][0]:
            out.append(None)
            continue
        while j + 1 < n and points[j + 1][0] <= t:
            j += 1
        lo = points[j]
        if lo[0] == t or j + 1 >= n:
            out.append(lo[1])
            continue
        hi = points[j + 1]
        out.append(lo[1] + (hi[1] - lo[1]) * (t - lo[0]) / (hi[0] - lo[0]) if hi[0] > lo[0] else lo[1])
    return out


def _exposure(rows: List[dict], equity: Optional[float]) -> dict:
    longs = sum(abs(r.get("value") or 0.0) for r in rows if r.get("side") == "long")
    shorts = sum(abs(r.get("value") or 0.0) for r in rows if r.get("side") == "short")
    gross = longs + shorts
    return {"longs": longs, "shorts": shorts, "gross": gross, "net": longs - shorts, "positions": len(rows),
            "leverage": (gross / equity) if equity else None}


# The full stack and the paper yardstick are sized on the stacks' margin model (stack_exec.margin_use): portfolio margin, the spot HYPE
# as collateral at 65% LTV, perps at 5x, the hedge at 10x. Mainnet refuses portfolio margin: on a standard or unified account the spot
# HYPE is paid for out of the dollars, and every perp needs its own margin (2026-11-18 lane H audit: $200,687 of equity carried $200,900
# of spot HYPE, $196k of account legs and $373k of carried perps; funded for real that needs about $258-315k). The desk shows both.
MARGIN_MODEL = "model margin (portfolio-margin assumption)"
STD_PERP_LEV = 5.0          # a perp's margin on a standard account when its maximum leverage is not known
STD_HEDGE_LEV = 10.0        # the HYPE hedge's perp short


def standard_capital(equity: Optional[float], positions: Optional[List[dict]], total: Optional[float] = None,
                     max_lev: Optional[Dict[str, float]] = None) -> dict:
    """Pure. The capital the book needs on a standard mainnet account (no portfolio margin): the spot HYPE paid for in full plus each
    perp's margin at the coin's maximum leverage (max_lev; STD_PERP_LEV when not known, STD_HEDGE_LEV for the HYPE hedge), or the equity
    when that is larger. Not equity plus them: the paper spot buys its HYPE on negative cash (hl_core_exec.PaperSpot), so the equity
    already holds those dollars (review of d9d3e8d: counting them twice put the lane H book at about twice the $294,610 it needs). positions: the open positions, account and carried (value in dollars; "<coin> spot" for spot; dollar balances are not
    positions). return: total over that capital, when total is given. Unknown (None) when the equity or the positions are."""
    out = {"capital": None, "return": None, "equity": equity, "needed": None, "spot_hype": None, "perp_gross": None, "perp_margin": None,
           "perp_lev": STD_PERP_LEV, "hedge_lev": STD_HEDGE_LEV, "assumed_lev": [],
           "note": "a standard account takes no portfolio margin: the spot HYPE is paid for in full and every perp needs its own margin"}
    if equity is None or positions is None:
        return out
    spot = gross = margin = 0.0
    assumed = set()
    for p in positions:
        coin, v = str(p.get("coin") or ""), abs(D.fnum(p.get("value"), 0.0) or 0.0)
        if "spot" in coin:
            if coin.replace(" spot", "") not in DOLLARS:
                spot += v
            continue
        lev = STD_HEDGE_LEV if coin == HEDGE else D.fnum((max_lev or {}).get(coin))
        if not lev:
            lev = STD_PERP_LEV
            assumed.add(coin)
        gross += v
        margin += v / lev
    cap = max(equity, spot + margin)
    out.update(capital=cap, needed=spot + margin, spot_hype=spot, perp_gross=gross, perp_margin=margin, assumed_lev=sorted(assumed),
               **{"return": (total / cap) if (total is not None and cap > 0) else None})
    return out


def full_stack(A: dict, S: dict) -> dict:
    """The account and the carried legs as one book since the reset. Pure. A: live_account's answer; S: shadow_view's.
    total = account + carried; carried = legs the mainnet pilot would hold + legs it would not + what cannot be split by market (the
    shadow's funding). by_coin sums to total and open sums to upnl, the same identities the account's own figures keep."""
    if not A.get("ok") or not S.get("ok"):
        return {"ok": False, "error": (A.get("error") if not A.get("ok") else S.get("error")) or "not available"}
    W = A.get("windows") or {}
    tr = W.get("track") or {}
    acct, carried = tr.get("total_pnl"), S["total"]
    total = (acct + carried) if acct is not None else None
    by = [{**r, "carried": False} for r in A.get("by_coin") or []]
    left = (acct - sum(r["total"] for r in by)) if acct is not None else 0.0
    if abs(left) >= 0.005:                                    # the account's total is equity less the baseline; what its markets do not add up to
        by.append({"coin": "account, not split by market", "realized": left, "open": 0.0, "volume": 0.0, "total": left, "carried": False, "note": True})
    by += [{"coin": r["coin"], "realized": r["realized"], "open": r["upnl"], "volume": r["volume"], "total": r["total"], "carried": True,
            "pilot": r["pilot"], "why": r.get("why")} for r in S["rows"] if abs(r["total"]) >= 0.005 or r["qty"]]
    if S.get("funding"):
        by.append({"coin": "carried funding", "realized": S["funding"], "open": 0.0, "volume": 0.0, "total": S["funding"], "carried": True, "note": True})
    if S.get("other"):
        by.append({"coin": "carried, not split by market", "realized": S["other"], "open": 0.0, "volume": 0.0, "total": S["other"], "carried": True, "note": True})
    carried_open = [{"book": "carried", "coin": r["coin"], "side": r["side"], "qty": r["qty"], "entry": r["entry"], "mark": r["mark"],
                     "value": r["value"], "upnl": r["upnl"], "carried": True, "pilot": r["pilot"], "pilot_why": r["pilot_why"],
                     "why": r.get("why"), "priced": r.get("priced"),
                     "marked_at": S.get("marked_at") if r.get("priced") == "last mark" else None} for r in S["rows"] if r["qty"]]
    known = A.get("open") is not None                       # the account's positions could be read: unknown is never counted as none
    opens = list(A.get("open") or []) + carried_open
    a_upnl = A.get("upnl")
    upnl = (a_upnl + S["open"]) if (known and a_upnl is not None) else None
    t0 = parse_ms(tr.get("since")) or 0
    readings = sorted(r for r in S.get("readings") or [] if r[0] >= t0)
    rkeys = [r[0] for r in readings]
    windows, curves = {}, {}
    for k, w in W.items():
        from_reset = bool(w.get("from_reset"))
        s_ms = parse_ms(w.get("since")) or 0
        c0 = 0.0 if from_reset else _at(readings, s_ms, rkeys)  # the carried figure when the period began; unknown when it was not being recorded
        c = (carried - c0) if c0 is not None else None
        a = w.get("total_pnl")
        windows[k] = {"since": w.get("since"), "from_reset": from_reset, "account": a, "carried": c, "total": (a + c) if (a is not None and c is not None) else None,
                      "realized": (w.get("net_realized") + S["realized"]) if (from_reset and w.get("net_realized") is not None) else None,
                      "open": upnl if from_reset else None}
        acc = ((A.get("curves") or {}).get(k) or {}).get("pnl") or []
        pts = []
        if c0 is not None and acc:
            # one point per recorded carried figure, the account's curve read at that instant; then the account curve's last point with the
            # carried figure now, so the line ends on the same two sources it is drawn from (no step to the headline at the end)
            rs = readings[bisect.bisect_left(rkeys, s_ms):]
            for (t, v), av in zip(rs, _at_many(acc, [t for t, _ in rs])):
                if av is not None:
                    pts.append([t, av + v - c0])
            if acc[-1][0] >= s_ms and (not pts or acc[-1][0] > pts[-1][0]):
                pts.append([acc[-1][0], acc[-1][1] + carried - c0])
            if len(pts) > 600:                                  # every n-th recorded point, and always the last
                step = -(-len(pts) // 600)
                pts = pts[:-1][::step] + [pts[-1]]
            if from_reset and pts and s_ms < pts[0][0] <= s_ms + 600_000:
                pts.insert(0, [s_ms, 0.0])                      # at the reset both counts are zero by definition; over a longer unrecorded
                                                                # stretch a straight line from zero would hide what the account did, so none
        first = pts[1][0] if (from_reset and len(pts) > 1 and pts[0][1] == 0.0 and pts[0][0] == s_ms) else (pts[0][0] if pts else None)
        if k in (A.get("curves") or {}):
            curves[k] = {"pnl": pts, "first_recorded": _iso(first) if first is not None else None,
                         "gap": bool(first is not None and first - s_ms > 600_000)}
    shut = [x for r in S["rows"] for x in r.get("closes") or []]
    eq = A.get("equity")
    feq = (eq + carried) if eq is not None else None
    acct_pos = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin"))]      # the account's dollar balances are not positions
    X = _exposure(acct_pos + carried_open, feq)
    X.update(account_gross=_exposure(acct_pos, eq)["gross"], account_positions=len(acct_pos), carried_positions=len(carried_open))
    if not known:                                             # the whole book's size is unknown while the account's part is
        X.update(longs=None, shorts=None, gross=None, net=None, positions=None, leverage=None, account_gross=None, account_positions=None)
    return {"ok": True, "at": A.get("at"), "since": tr.get("since"), "account": acct, "carried": carried, "total": total,
            "carried_held": S["held"], "carried_not_held": S["not_held"], "carried_unsplit": S["unsplit"], "carried_funding": S.get("funding"),
            "realized": (tr.get("net_realized") + S["realized"]) if tr.get("net_realized") is not None else None, "upnl": upnl,
            "account_upnl": a_upnl, "carried_upnl": S["open"], "account_positions_known": known,
            # the carried legs' realized part split the way the account's is (closed, costs, funding), so the cards can show each in full
            "carried_closed": sum(r.get("gross") or 0.0 for r in S["rows"]), "carried_cost": sum(r.get("cost") or 0.0 for r in S["rows"]),
            "carried_volume": sum(r.get("volume") or 0.0 for r in S["rows"]), "carried_other": S.get("other") or 0.0,
            # the whole book's closed positions, margin and leverage, so the desk's top line can be the full stack's (owner, 2026-11-18)
            "carried_closed_n": len(shut), "carried_wins": sum(1 for x in shut if x > 0), "carried_losses": sum(1 for x in shut if x < 0),
            "carried_won": sum(x for x in shut if x > 0), "carried_lost": -sum(x for x in shut if x < 0),
            "margin_use": S.get("margin_use"), "margin_at": S.get("margin_at"), "margin_model": MARGIN_MODEL,
            "margin_target": D.MODEL_MARGIN_TARGET, "margin_trigger": S.get("margin_trigger") or D.MODEL_MARGIN_TRIGGER,
            "standard": standard_capital(feq, (list(A.get("open") or []) + carried_open) if known else None, windows.get("track", {}).get("total")),
            "rebuilt_until": S.get("rebuilt_until"), "equity": feq, "account_equity": eq,
            "by_coin": sorted(by, key=lambda r: -r["total"]), "open": opens, "windows": windows, "curves": curves, "exposure": X,
            "carried_gross": sum(abs(r["value"] or 0.0) for r in carried_open),
            "legs": len(carried_open), "priced": S.get("priced"), "stale": list(S.get("stale") or []), "marked_at": S.get("marked_at"),
            "gear": S.get("gear"), "approximate": bool(S.get("approximate")), "notes": list(S.get("notes") or []),
            "flat_at_reset": S.get("flat_at_reset"), "spot_flat_at_reset": S.get("spot_flat_at_reset"), "from_baseline": S.get("from_baseline")}


def attribution(A: dict, S: dict, F: dict) -> dict:
    """Pure. What earned and what cost since the reset, by part of the book (owner, 2026-11-18: "how is real + simulated not more profit?").
    A: live_account; S: shadow_view (after the gear); F: full_stack(A, S). Groups: the account's real fills; the carried legs the mainnet
    pilot would hold; the isolated extra markets it would not; the HYPE hedge (its perp short and its spot); the carried funding, which
    the shadow keeps as one total. Each: closed (gross), costs, funding, open, total. The groups add up to the full stack's total exactly:
    the account's part is its own total (equity less the baseline), with what its fills do not explain as "other".
    The hedge's payback: its costs since the reset over the carried funding's rate so far (the shadow does not split funding by market,
    and the hedge's short is most of the carried size), so it is said as an estimate."""
    W = ((A.get("windows") or {}).get("track") or {})
    fees, fund, nr = W.get("fees"), W.get("funding"), W.get("net_realized")
    acct = F.get("account")
    if acct is None or fees is None or fund is None or nr is None:
        return {"ok": False, "error": "the account's figures since the reset are not available"}
    if A.get("open") is None or A.get("upnl") is None:     # its open part is unknown, so is the split of its total
        return {"ok": False, "error": "the account's open positions could not be read"}
    closed_a = nr + fees - fund
    groups = [{"key": "account", "name": "Real account (testnet fills)", "closed": closed_a, "costs": fees, "funding": fund,
               "open": A.get("upnl") or 0.0, "other": acct - (nr + (A.get("upnl") or 0.0)), "total": acct, "simulated": False}]
    part = {"pilot": [], "extra": [], "hedge": []}
    for r in S.get("rows") or []:
        c = str(r["coin"])
        k = "hedge" if c in (HEDGE, HEDGE + " spot") else ("pilot" if r.get("pilot") else "extra")
        part[k].append(r)
    names = {"pilot": "Carried: legs the mainnet pilot would hold", "extra": "Carried: isolated extra markets",
             "hedge": "Carried: HYPE hedge (perp short + spot)"}
    for k in ("pilot", "extra", "hedge"):
        rs = part[k]
        g = {"key": k, "name": names[k], "closed": sum(r.get("gross") or 0.0 for r in rs), "costs": sum(r.get("cost") or 0.0 for r in rs),
             "funding": 0.0, "open": sum(r.get("upnl") or 0.0 for r in rs), "other": 0.0, "simulated": True, "legs": len([r for r in rs if r.get("qty")]),
             "size": sum(abs(r.get("value") or 0.0) for r in rs)}
        g["total"] = g["closed"] - g["costs"] + g["open"]
        groups.append(g)
    cf, co = S.get("funding") or 0.0, S.get("other") or 0.0
    groups.append({"key": "carried_funding", "name": "Carried funding, and what is not split by market", "closed": 0.0, "costs": 0.0, "funding": cf,
                   "open": 0.0, "other": co, "total": cf + co, "simulated": True})
    since = S.get("funding_from") or parse_ms(W.get("since"))   # funding is counted from here: the reset, or later when it was first seen
    hours = max((time.time() * 1000 - since) / 3_600_000, 0.0) if since else 0.0
    h = next(g for g in groups if g["key"] == "hedge")
    per_day = cf / hours * 24 if hours >= 1 else None
    payback = {"cost": h["costs"], "funding_per_day": per_day, "hours": hours,
               "days": (h["costs"] / per_day) if (per_day and per_day > 0 and h["costs"] > 0) else None,
               "funding_from": _iso(int(since)) if since else None,
               "note": "the hedge's trading costs since the reset (putting it on and every rebalance) over the carried funding's rate; that funding "
                       "is one total for every carried leg and the hedge's short is most of the carried size, so this is an estimate"}
    return {"ok": True, "groups": groups, "total": sum(g["total"] for g in groups), "full_total": F.get("total"), "hedge_payback": payback,
            "before_costs": sum(g["closed"] + g["open"] for g in groups), "costs": sum(g["costs"] for g in groups),
            "funding": sum(g["funding"] for g in groups), "other": sum(g["other"] for g in groups)}


COMPARE_RUNNER = "stack_combo"


def paper_compare(runner: str = COMPARE_RUNNER) -> dict:
    """The mainnet comparison line: the paper runner that is what the mainnet pilot would trade ($10,000 at mainnet prices with modelled
    costs, at the stack's base size), its return since the testnet reset, from its own journal. The pilot holds neither the HYPE hedge nor
    the isolated-only builder markets, so this is a yardstick beside the account and the full stack, never added to either. Base: the last
    equity at or before the reset (the first after it when the journal starts later, said so)."""
    reset = track_reset(True)
    since = int(reset["ms"] or 0)
    try:
        jp = D.runner_dir(runner) / "journal.jsonl"
    except Exception:
        return {"ok": False, "runner": runner, "error": f"no paper runner {runner} on this PC"}
    pts = []
    for j in _read_since(jp, since - 6 * 3_600_000, lambda j: parse_ms(j.get("ran")), fields=("ran", "equity")):
        t, e = parse_ms(j.get("ran")), D.fnum(j.get("equity"))
        if t is not None and e:
            pts.append((t, e))
    before, after = [p for p in pts if p[0] <= since], [p for p in pts if p[0] > since]
    if not before and not after:
        return {"ok": False, "runner": runner, "error": f"{runner}'s journal has no equity since the reset"}
    b, n = (before[-1] if before else after[0]), (after or before)[-1]
    # how much of its margin the paper book uses, by the stack's own margin model (owner, 2026-11-18: "the simulated mainnet should be
    # trading with the sizing that uses 80% of the margin"): stack_exec sizes the book to that ceiling, and last_run.json says what it used
    last = D.jload(D.runner_dir(runner) / "last_run.json")
    # its return at each pass from the base on, so the desk can draw it beside the full stack (owner, 2026-11-18: "what mainnet would look like")
    curve = [[max(b[0], since), 0.0]] + [[t, e / b[1] - 1] for t, e in after if t > max(b[0], since)]   # from the reset, never before it
    return {"ok": True, "runner": runner, "since": reset["since"], "base_equity": b[1], "base_at": _iso(b[0]), "equity": n[1], "at": _iso(n[0]),
            "return": n[1] / b[1] - 1, "base_after_reset": not before, "label": "paper at mainnet prices", "curve": curve,
            "margin_use": D.fnum(last.get("margin_use")), "margin_at": last.get("ran"), "margin_model": MARGIN_MODEL,
            "margin_target": D.MODEL_MARGIN_TARGET, "margin_trigger": D.fnum(last.get("margin_trigger")) or D.MODEL_MARGIN_TRIGGER}


RESET_KEYS = ("testnet_since", "testnet_baseline_equity", "testnet_baseline_positions", "testnet_baseline_shadow", "testnet_baseline_shadow_note",
              "testnet_baseline_gear", "testnet_shadow_baseline")


def reset_record(now=None, info=None, mids_fn=None) -> dict:
    """now: epoch milliseconds or an ISO time (default: the clock); info, mids_fn: stand-ins for the exchange reads (tests).
    For the Reset control (controls.py, owner only, DANGER, typed "RESET TESTNET"): the complete new content of state/app/desk.json
    for a reset at this instant. The control writes the returned dict as it is (atomically: temp file + os.replace) and audits it; this
    writes nothing, sends nothing and changes no trading state. Pure apart from the reads: the testnet account (balance and positions at
    their marks), the testnet copy's simulated-legs files, mainnet mids, the loop's gear, desk.json itself.

    Returns every key desk.json holds now except the reset's own, and: testnet_since (now, to the second, UTC "Z"),
    testnet_baseline_equity (the account's equity now), testnet_baseline_positions ({coin: [signed qty, mark]} for every perp held),
    testnet_baseline_shadow and testnet_baseline_shadow_note (shadow_baseline_now; None with the reason when the simulated legs cannot be
    read), testnet_baseline_gear (the gear of the loop's last pass), and previous_resets: the old list plus the reset keys desk.json held
    until now, with replaced_at. The legacy key testnet_shadow_baseline moves into previous_resets. Raises ValueError, and nothing
    should be written, when the account's balance cannot be read: a reset needs the balance it counts from."""
    now_ms = (int(now) if isinstance(now, (int, float)) else parse_ms(now) if now is not None else int(time.time() * 1000)) // 1000 * 1000
    addr = D.testnet_address()
    if not addr:
        raise ValueError("there is no testnet account address yet, so there is no balance to reset the count to")
    st = account_state(addr, True, info or (lambda body: _info(body, True)))
    if not st.get("equity_ok") or not st.get("equity"):
        raise ValueError(f"the account balance could not be read ({st.get('error') or 'no equity'}): the reset was not recorded; try again")
    positions = {}
    for p in st.get("positions") or []:
        c = str(p.get("coin") or "")
        if "spot" in c or is_spot(c) or not p.get("qty") or not p.get("mark"):
            continue
        positions[c] = [float(p["qty"]) * (1 if p.get("side") == "long" else -1), float(p["mark"])]
    try:
        tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
        v = _read_state(D.runner_dir(tn) / D.TESTNET_SUB / "shadow" / "paper_venue.json")[0] if tn else None
        coins = sorted(set((v or {}).get("qty") or {}) | {HEDGE})
        try:
            mids = (mids_fn or mainnet_mids)(coins) or {}
        except Exception:
            mids = {}
        sh = shadow_baseline_now(mids=mids, now_ms=now_ms)
    except ShadowUnavailable as e:
        sh = {"testnet_baseline_shadow": None, "testnet_baseline_shadow_note": f"Not saved at the reset, {_iso(now_ms)}: {e}. The simulated legs are "
              f"counted from their fills and marked approximate."}
    except Exception as e:
        sh = {"testnet_baseline_shadow": None, "testnet_baseline_shadow_note": f"Not saved at the reset, {_iso(now_ms)}: {type(e).__name__}: {str(e)[:120]}"}
    old = D.jload(D.APP / "desk.json")
    if (D.APP / "desk.json").exists() and not (isinstance(old, dict) and old):    # unreadable: a reset would silently drop previous_resets (review)
        raise ValueError("state/app/desk.json exists but cannot be read, so the reset would lose the record of earlier resets: nothing was written")
    old = old if isinstance(old, dict) else {}
    prev = list(old.get("previous_resets") or [])
    was = {k: old[k] for k in RESET_KEYS if k in old}
    if was:
        prev.append({**was, "replaced_at": _iso(now_ms)})
    out = {k: v for k, v in old.items() if k not in RESET_KEYS and k != "previous_resets"}
    out.update(testnet_since=_iso(now_ms), testnet_baseline_equity=float(st["equity"]), testnet_baseline_positions=positions,
               testnet_baseline_gear=gear_since(now_ms, use_saved=False)["gear"], previous_resets=prev, **sh)
    return out


def risk_view(A: dict, tn: Optional[str], active: str) -> dict:
    """What the account is carrying now and how far it is from its stops."""
    if not A.get("ok"):
        return {}
    eq = A.get("equity") or None                            # None when the exchange's balance could not be read: no ratio is made up from it
    known = A.get("open") is not None                       # None when the positions could not be read: not "flat", not "no liquidation"
    pos = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin"))]
    longs = sum(p["value"] or 0 for p in pos if p["side"] == "long")
    shorts = sum(p["value"] or 0 for p in pos if p["side"] == "short")
    gross = longs + shorts
    liq = []
    for p in pos:
        if p.get("liq") and p.get("mark"):
            liq.append({"coin": p["coin"], "side": p["side"], "dist": abs(p["mark"] - p["liq"]) / p["mark"], "liq": p["liq"], "mark": p["mark"]})
    liq.sort(key=lambda r: r["dist"])
    try:
        from apex.live import mainnet as mn
        cfg = mn.config()
        max_dd, max_day = float(cfg.get("max_dd") or 0.10), float(cfg.get("max_day") or 0.03)
    except Exception:
        max_dd, max_day = 0.10, 0.03
    dd = day = None
    hist = A.get("history") or {}
    base = "" if active == "mainnet" else "perp"
    since = A.get("track_since")
    t0 = _ms(since) if since else 0
    # The peak is the highest the account has stood since the count began: the balance at a reset, the exchange's history from then
    # and the desk's own curve since then (finer than the history, and the only one that has the hours just after a reset).
    vals = [v for v in (hist.get(base + ("AllTime" if base else "allTime")) or {}).get("value", []) if v[0] >= t0]
    vals += [v for v in ((A.get("curves") or {}).get("track") or {}).get("value") or [] if v[0] >= t0]
    fl = A.get("flows") or {}
    base_eq = D.fnum(A.get("baseline_equity"))
    peak = None
    if eq and base_eq:
        # From a reset the peak is counted on P&L, then put in today's money: each value less the reset balance less what had been paid in
        # by then is the P&L then, and the peak is the balance plus everything paid in since plus the best P&L. A $50,000 withdrawal is not a
        # 25% drawdown (2026-11-18 review). Without the times of the payments, each value is taken as after all of them.
        net = D.fnum(fl.get("net"), 0.0) or 0.0
        ev = sorted((int(t), float(x)) for t, x in (fl.get("events") or []))
        paid = lambda t: sum(x for te, x in ev if te <= t) if ev else net
        best = max([0.0, eq - base_eq - net] + [v - base_eq - paid(t) for t, v in vals])
        peak = base_eq + net + best
        dd = max(0.0, 1 - eq / peak) if peak > 0 else None
    elif eq:
        peak = max([v for _, v in vals] + [eq])
        dd = 1 - eq / peak if peak else None
    # The last 24 hours, a rolling window that never reaches back past a reset: the window's P&L over the balance it started from.
    w1 = (A.get("windows") or {}).get("1d") or {}
    dayv = (hist.get(base + ("Day" if base else "day")) or {}).get("value") or []
    if eq and w1.get("total_pnl") is not None and eq - w1["total_pnl"] > 0:
        day = w1["total_pnl"] / (eq - w1["total_pnl"])
    elif dayv and eq and dayv[0][1] and dayv[0][0] >= t0:
        day = eq / dayv[0][1] - 1
    top = sorted(pos, key=lambda p: -(p["value"] or 0))[:10]
    if not known:
        longs = shorts = gross = None
    return {"equity": eq, "gross": gross, "net": (longs - shorts) if known else None, "longs": longs, "shorts": shorts,
            "leverage": (gross / eq) if (eq and known) else None, "positions_known": known,
            "margin_used": A.get("margin_used") if A.get("margin_used") is not None else (sum(p.get("margin") or 0 for p in pos) if known else None),
            "available": A.get("available"), "maintenance": A.get("maintenance"), "positions": len(pos) if known else None,
            "top": [{"coin": p["coin"], "side": p["side"], "value": p["value"], "share": (p["value"] / gross) if gross else None} for p in top],
            "liquidation": liq[:8] if known else None, "drawdown": dd, "max_dd": max_dd, "day": day, "max_day": max_day,
            "day_label": "last 24 h", "day_since": w1.get("since"), "day_from_reset": bool(w1.get("from_reset")), "peak": peak,
            "limits_note": "the real-money limits (Go live); the testnet copy is held to its own runner's limits",
            "gear": (D.fnum(D.text(D.TESTNET / "gear.txt")) if active == "testnet" else None)}


def _ms(iso: str) -> int:
    return parse_ms(iso) or 0


HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"


def benchmark(since: Optional[str]) -> dict:
    """BTC and Hyperliquid's own HLP vault over the same period, from Hyperliquid mainnet's public data. Cached 10 minutes."""
    def build():
        out = {"since": since}
        start = _ms(since) if since else int(time.time() * 1000) - 7 * 86_400_000
        try:
            c = _info({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1h", "startTime": start, "endTime": int(time.time() * 1000)}}, testnet=False)
            if c:
                out["btc"] = [[int(k["t"]), _f(k["c"])] for k in c]
                out["btc_return"] = _f(c[-1]["c"]) / _f(c[0]["o"]) - 1
        except Exception as e:
            out["btc_error"] = f"{type(e).__name__}"
        try:
            v = _info({"type": "vaultDetails", "vaultAddress": HLP}, testnet=False) or {}
            out["hlp_name"] = v.get("name")
            out["hlp_apr"] = _f(v.get("apr"), None)
            for period, h in v.get("portfolio") or []:
                if period == "week":
                    pts = [[int(t), _f(x)] for t, x in h.get("pnlHistory") or []]
                    av = [[int(t), _f(x)] for t, x in h.get("accountValueHistory") or []]
                    out["hlp_week"] = {"pnl": pts, "value": av}
        except Exception as e:
            out["hlp_error"] = f"{type(e).__name__}"
        return out
    return D.CACHE.get(f"desk:bench:{since}", 600, build)


def testnet_slippage(since: Optional[str]) -> dict:
    """Slippage the testnet copy recorded against the mid at each order, from its journals, since tracking began."""
    since_ms = parse_ms(since) or 0
    files = sorted((D.EXEC).glob("*/testnet/journal.jsonl"))
    sigs, quiet = [], True
    for f in files:
        try:
            st = f.stat()
        except OSError:
            continue
        sigs.append((str(f), _file_sig(st)))
        quiet = quiet and _settled(st)
    memo_key = (since_ms, tuple(sigs))
    if quiet:                                                     # no journal changed since the last answer: that answer, not a re-merge
        with _STATE_LOCK:
            hit = _SLIP_MEMO.get(memo_key)
        if hit is not None:
            return dict(hit)
    vals = []
    for f in files:                                               # every pass since the tracking start, not a 2 MB tail
        for j in _read_since(f, since_ms, lambda j: parse_ms(j.get("ran")), fields=("ran", "slippage_bp")):
            vals += [float(v) for v in (j.get("slippage_bp") or {}).values() if isinstance(v, (int, float))]
    vals.sort()
    out = {"n": len(vals), "mean_bp": (sum(vals) / len(vals)) if vals else None, "median_bp": vals[len(vals) // 2] if vals else None,
           "worst_bp": max(vals, key=abs) if vals else None}
    if quiet:
        with _STATE_LOCK:
            if len(_SLIP_MEMO) >= 8:
                _SLIP_MEMO.pop(next(iter(_SLIP_MEMO)))
            _SLIP_MEMO[memo_key] = dict(out)
    return out


def export_rows(kind: str, account: str = "testnet") -> List[dict]:
    """Rows for the accounting CSV: every fill, every funding payment, or every closed position, for one live account."""
    testnet = account != "mainnet"
    addr = D.testnet_address() if testnet else mainnet_address()
    if not addr:
        return []
    acct = live_account(addr, testnet=testnet)
    fills, funding = RAW.get((addr, testnet), ([], []))
    iso = lambda ms: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(ms or 0) / 1000))
    if kind == "fills":
        return [{"time_utc": iso(f.get("time")), "coin": f.get("coin"), "direction": f.get("dir"), "side": "buy" if f.get("side") == "B" else "sell",
                 "size": f.get("sz"), "price": f.get("px"), "notional_usd": round(_f(f.get("sz")) * _f(f.get("px")), 6), "fee_usd": f.get("fee"),
                 "fee_token": f.get("feeToken"), "closed_pnl_usd": f.get("closedPnl"), "liquidity": "taker" if f.get("crossed") else "maker",
                 "order_id": f.get("oid"), "trade_id": f.get("tid"), "tx_hash": f.get("hash")} for f in sorted(fills, key=lambda x: int(x.get("time") or 0))]
    if kind == "funding":
        return [{"time_utc": iso(x.get("time")), "coin": (x.get("delta") or {}).get("coin"), "funding_usd": (x.get("delta") or {}).get("usdc"),
                 "position_size": (x.get("delta") or {}).get("szi"), "rate": (x.get("delta") or {}).get("fundingRate"), "tx_hash": x.get("hash")}
                for x in sorted(funding, key=lambda x: int(x.get("time") or 0))]
    return [{"opened_utc": c.get("opened"), "closed_utc": c.get("closed"), "coin": c.get("coin"), "side": c.get("side"), "size": c.get("qty"),
             "entry": c.get("entry"), "exit": c.get("exit"), "closed_pnl_usd": c.get("gross"), "fees_usd": c.get("fees"), "funding_usd": c.get("funding"),
             "net_pnl_usd": c.get("pnl")} for c in (acct.get("closed_all") if acct.get("closed_all") is not None else acct.get("closed")) or []]


def mainnet_address() -> Optional[str]:
    try:
        from apex.live import mainnet as mn
        return (mn.config().get("address") or "").strip() or None
    except Exception:
        return None


# ------------------------------------------------------------------------------------------------ strategies by day
def strategy_days() -> List[dict]:
    """Each forward-scored strategy's win rate by day: the share of scored days with a positive net return."""
    def build():
        out = []
        try:
            import pandas as pd
        except ImportError:
            return out
        for folder in (D.STATE / "fund" / "hl_shadow", D.STATE / "fund" / "statarb_shadow"):
            for p in sorted(folder.glob("*_daily.parquet")):
                name = p.name[: -len("_daily.parquet")]
                try:
                    df = pd.read_parquet(p)
                    col = "net" if "net" in df.columns else df.select_dtypes("number").columns[0]
                    r = df[col].astype(float).dropna()
                except Exception:
                    continue
                if not len(r):
                    continue
                eq = (1 + r).cumprod()
                out.append({"name": name, "days": int(len(r)), "up": int((r > 0).sum()), "down": int((r < 0).sum()),
                            "win_rate": float((r > 0).sum() / max(1, ((r > 0) | (r < 0)).sum())), "total": float(eq.iloc[-1] - 1),
                            "best": float(r.max()), "worst": float(r.min()), "max_dd": float((1 - eq / eq.cummax()).max())})
        est = D.jload(D.STATE / "fund" / "estate_shadow" / "summary.json").get("rules") or {}
        for k, v in est.items():
            out.append({"name": k, "days": v.get("stored_days"), "trades": v.get("closed"), "total": v.get("total_net"), "win_rate": None, "estate": True})
        return out
    return D.CACHE.get("desk:strategies", 300, build)


# ------------------------------------------------------------------------------------------------ the page
TIMINGS: Dict[str, float] = {}       # seconds each part of the last desk build took; /api/desk returns them


def desk() -> dict:
    import time as _t
    t0 = _t.time()
    def lap(k):
        nonlocal t0
        TIMINGS[k] = round(_t.time() - t0, 2)
        t0 = _t.time()
    books = []
    for name in D.RUNNER_ORDER:
        try:                                                # a runner folder that is missing or unreadable costs that one book, not the desk
            if not (D.runner_dir(name) / "journal.jsonl").exists():
                continue
        except Exception:
            continue
        try:
            books.append(paper_book(name))
        except Exception as e:
            books.append({"book": name, "error": f"{type(e).__name__}: {e}", "open": [], "closed": [], "trades": [], "stats": stats([])})
    lap("paper_books")
    live = live_account()
    lap("testnet_account")
    mn_addr = mainnet_address()
    main = live_account(mn_addr, testnet=False) if mn_addr else {"ok": False, "book": "mainnet account", "venue": "Hyperliquid mainnet",
                                                                 "error": "not connected yet: enter the account address on Go live"}
    try:
        from apex.live import mainnet as mn
        armed = bool(mn.armed())
    except Exception:
        armed = False
    active = "mainnet" if (armed and main.get("ok")) else "testnet"
    ready = None
    if not armed:                                           # the owner's mainnet checklist in one line, from the saved check only
        try:
            ready = D.readiness_brief()
        except Exception:
            ready = None
    lap("mainnet_account")
    full = {"ok": False, "error": "the full stack is the testnet copy's: real money shows the account alone"}
    if active == "testnet":                                 # the account and the legs carried beside it, as one book since the reset
        try:
            sv = shadow_view()
            full = full_stack(live, sv)
            if full.get("ok") and sv.get("ok"):
                try:
                    full["attribution"] = attribution(live, sv, full)
                except Exception as e:                      # the table goes, the full stack stays
                    full["attribution"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        except Exception as e:
            full = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    lap("full_stack")
    compare = paper_compare() if active == "testnet" else {"ok": False, "error": "the comparison is the testnet copy's"}
    at_mainnet = account_at_mainnet(live) if active == "testnet" else {"ok": False, "error": "the real-money account is on mainnet's prices"}
    lap("compare")
    A = main if active == "mainnet" else live
    risk = risk_view(A, None, active)
    every = [c for b in books for c in b["closed"]]
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip() or None
    curves = {}
    for name in [tn] if tn else []:
        try:
            cv, _ = D._journal_curve(D.runner_dir(name) / "journal.jsonl")
            curves[name] = cv
        except Exception:
            pass
    try:
        tsum = D.runner_summary(f"{tn}/{D.TESTNET_SUB}") if tn else {}
        curves["testnet account"] = tsum.get("curve") or []
    except Exception:
        pass
    lap("curves")
    bench = benchmark(A.get("track_since"))
    lap("benchmark")
    slip = testnet_slippage(live.get("track_since")) if active == "testnet" else None
    lap("slippage")
    sdays = strategy_days()
    lap("strategy_days")
    read_ms = A.get("read_ms")                              # the account figures may come from the cache: when they were read, and how long ago
    return {
        "account_read_at": _iso(read_ms) if read_ms else None,
        "account_read_age_s": max(0.0, time.time() - read_ms / 1000) if read_ms else None,
        "at": D.iso_now(), "testnet_runner": tn, "live": live, "mainnet": main, "active": active, "mainnet_armed": armed, "mainnet_readiness": ready, "full": full, "compare": compare, "at_mainnet": at_mainnet,
        "risk": risk, "benchmark": bench, "slippage": slip, "timings": dict(TIMINGS), "engine": engine() if active == "testnet" else {},
        "paper": {"books": [{k: b[k] for k in ("book", "stats", "upnl", "exposure", "equity")} | {"open_n": len(b["open"])} for b in books],
                  "stats": stats(every), "upnl": sum(b.get("upnl") or 0 for b in books)},
        "closed": sorted(every, key=lambda c: c.get("closed") or "")[-800:][::-1],          # paper books; each live account carries its own
        "open": sorted([p for b in books for p in b["open"]], key=lambda p: -(p["value"] or 0))[:400],
        "trades": sorted([t for b in books for t in b["trades"]], key=lambda t: t["t"] or "")[-120:][::-1],
        "strategies": sdays, "curves": curves,
    }
