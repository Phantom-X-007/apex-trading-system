"""In-flight order records: what was about to be sent, written to disk before it went, and closed once the venue's answer is known.

Why
  An order whose answer never arrived (a timeout, a dropped connection, a crash or a power cut between the send and the answer) is the
  one order nothing else explains: the venue may hold a fill, a resting order or nothing at all under its client id, and until
  2026-11-20 neither copy kept enough to ask. The testnet copy kept only the id (owned.json, so the start check could explain a fill),
  and mainnet only the id and its time (sent_cloids.jsonl, for the foreign-fill check). Both had to rebuild the rest from positions,
  which is how a position could end up held by the account and by no book (the stuck legs of 2026-11-18).

What
  One JSON line per event, appended and flushed (fsync'd for an opening record) before the order goes:
    {"c": cloid, "t": ms, "ev": "open", "coin": ..., "side": +1/-1, "qty": ..., "pass": ...}
  and, once the answer establishes it, a closing line under the same id:
    {"c": cloid, "t": ms, "ev": "close", "outcome": fill | rest | reject | cancel | unsent | absent, "via": ...}
  An answer that establishes nothing (accepted without a size, a timeout) writes no close: the record stays open, and the next start's
  reconcile (apex/live/reconcile.py) asks the venue about it by client id (orderStatus, then the fills since it was sent). Nothing here
  ever sends an order again.

  Mainnet keeps its records in the file it already fsyncs before each send (mainnet.SENT): its lines are the open records, with the
  order's fields added, so there is one durable write per order, not two. The testnet copy writes its own file, INFLIGHT, beside owned.json.
  A closing line is flushed but not fsync'd: a close lost to a power cut leaves the record open, and the next start asks the venue, which
  is the safe side and costs one read.
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

INFLIGHT = "inflight.jsonl"
OPEN, CLOSE = "open", "close"
FILL, REST, REJECT, CANCEL, UNSENT, ABSENT = "fill", "rest", "reject", "cancel", "unsent", "absent"
OUTCOMES = (FILL, REST, REJECT, CANCEL, UNSENT, ABSENT)
KEEP_D = 7.0                 # closed records older than this are dropped when the file is compacted; open ones are always kept
COMPACT_OVER = 2000          # lines past KEEP_D before the file is rewritten: now and then, not at every read


def _ms(now_ms: Optional[int]) -> int:
    return int(time.time() * 1000) if now_ms is None else int(now_ms)


# Before every append the file's last byte was read back, to see whether a power cut had left its last line without an end. Opening a
# file to read it just after it was written is the slow step on the owner's PC: 6 to 7 ms whatever the file's size, against 0.15 ms
# for the append and nothing for a stat (measured 2026-12-09, tests/hl_order_path_bench.py). Every order paid it for its close record
# and every pass for its journal line. _TAIL keeps how each file looked (its identity, size and modification time) once this process
# had appended whole lines to it and closed it. A file that still looks exactly so ends in the newline this process wrote, so nothing
# is read. Any other file is read as before: one this process has not written (so a file cut by a power cut always is, as that process
# is gone), one that another writer appended to, cut, rewrote or replaced, and one whose own append here failed part way.
# A write that keeps the size must show too, on a file system whose clock ticks coarsely (4 ms on ext4) as on NTFS (100 ns): after
# its own append this process sets the file's time BACKDATE_NS back, to before the write it has just made, and vouches for the file
# only when the file system kept that. Every later write is stamped at or after the time of this one, so it never shows the kept time.
_TAIL: Dict[str, tuple] = {}
BACKDATE_NS = 1_000


def path_key(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def look(st: os.stat_result) -> tuple:
    """A file's identity, size and modification time. A file whose look has not changed is taken as unchanged."""
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def torn_tail(path, pre: tuple) -> bool:
    """Whether the non-empty file that looks pre (as opened for append) ends in a line with no end, left by a power cut mid-append:
    the next line must not join it. Answered without a read when the file is exactly as this process's last whole append left it
    (never on a file system that gives a file no identity: st_ino 0)."""
    if pre[1] and _TAIL.get(path_key(path)) == pre:
        return False
    with open(path, "rb") as r:
        r.seek(-1, os.SEEK_END)
        return r.read(1) != b"\n"


def whole_tail(path, pre: tuple, data: bytes) -> None:
    """After data (whole lines) was appended to the file that looked pre when it was opened, and the file was closed: its time is set
    back one step and how it then looks is kept for torn_tail. A file that is not that one at that size any more (another writer got
    in between, or the path was replaced) is not vouched for. Never raises."""
    key = path_key(path)
    _TAIL.pop(key, None)
    if not data:                                     # nothing was written here: nothing to vouch for
        return
    try:
        st = os.stat(path)
        if look(st)[:3] != (pre[0], pre[1], pre[2] + len(data)):
            return
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns - BACKDATE_NS))
        back = look(os.stat(path))
        if back[:3] == look(st)[:3] and back[3] < st.st_mtime_ns:     # a file system that cannot keep the earlier time is never vouched for
            _TAIL[key] = back
    except OSError:
        pass


def append_lines(path: Path, recs: Sequence[Mapping], header: Optional[Mapping] = None, sync: bool = True) -> None:
    """Appends one JSON line per record. A file that is new or empty starts with header (mainnet's {"since": ms}). A last line left
    without its end by a power cut mid-append gets one first, so the new line never joins it (torn_tail). With sync the bytes are on
    disk before this returns. Raises OSError when they cannot be written: the caller decides whether the order may still go."""
    path = Path(path)
    try:
        f = open(path, "ab")
    except FileNotFoundError:                        # its folder is not there yet
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "ab")
    with f:
        pre = look(os.fstat(f.fileno()))             # the file before this append; its size is where the append starts
        if pre[2] == 0:
            data = (json.dumps(dict(header)) + "\n").encode("utf-8") if header is not None else b""
        else:
            data = b"\n" if torn_tail(path, pre) else b""
        data += "".join(json.dumps(dict(x), default=str) + "\n" for x in recs).encode("utf-8")
        f.write(data)
        f.flush()
        if sync:
            os.fsync(f.fileno())
    whole_tail(path, pre, data)


def open_line(cloid: str, coin: str, side: int, qty: float, pass_id=None, now_ms: Optional[int] = None) -> dict:
    """The open record of one order, as append_lines writes it."""
    try:
        q = float(qty)
    except (TypeError, ValueError):
        q = None
    return {"c": str(cloid).lower(), "t": _ms(now_ms), "ev": OPEN, "coin": str(coin), "side": int(side),
            "qty": q if q is not None and math.isfinite(q) else None, "pass": None if pass_id is None else str(pass_id)}


def record_open(path: Path, orders: Iterable[Mapping], pass_id=None, now_ms: Optional[int] = None, header: Optional[Mapping] = None) -> None:
    """The open records of one send (one order, or every order of a batch) in one durable write. orders: cloid, coin, side, qty."""
    t = _ms(now_ms)
    lines = [open_line(o["cloid"], o["coin"], o["side"], o["qty"], pass_id, t) for o in orders]
    if lines:
        append_lines(path, lines, header=header)


def record_close(path: Path, cloid: str, outcome: Optional[str], via: str = "answer", detail: str = "", now_ms: Optional[int] = None) -> bool:
    """Closes one record on an established outcome. None (nothing established) writes nothing and leaves it open. Never raises: the
    order has gone, and a close that cannot be written only means the next start asks the venue. True when a line was written."""
    if outcome not in OUTCOMES:
        return False
    try:
        rec = {"c": str(cloid).lower(), "t": _ms(now_ms), "ev": CLOSE, "outcome": outcome, "via": via}
        if detail:
            rec["detail"] = str(detail)[:160]
        append_lines(path, [rec], sync=False)
        return True
    except Exception:                                # OSError, a path that is not a file: the record stays open
        return False


def outcome_of(answer) -> Optional[str]:
    """What a ccxt create_order answer establishes about one order: FILL (a size and a price came back), REST (accepted and resting,
    nothing filled), CANCEL or REJECT (the exchange said so, nothing filled), or None (accepted with nothing established)."""
    if not isinstance(answer, Mapping):
        return None

    def num(k):
        try:
            v = float(answer.get(k))
            return v if math.isfinite(v) else None
        except (TypeError, ValueError):
            return None
    filled, avg = num("filled"), num("average")
    if filled is not None and filled > 0 and avg is not None and avg > 0:
        return FILL
    status = str(answer.get("status") or "").lower()
    if filled is not None and filled > 0:
        return None                                  # a size without a price: established that something traded, not what
    if status == "open":
        return REST
    if status in ("canceled", "cancelled", "expired"):
        return CANCEL
    if status == "rejected":
        return REJECT
    return None


TRANSIENT_WORDS = ("429", "too many requests", "rate limit", "timeout", "timed out", "temporarily", "unavailable", "connection",
                   "network", "502", "503", "504", "bad gateway", "gateway")


def refused(e: BaseException) -> bool:
    """The exchange looked at the order and said no (ccxt's ExchangeError family, not a network fault and not a transient word in the
    text). Anything else leaves the record open: a timeout may have reached the book. mainnet.refused_by_exchange is this."""
    try:
        from ccxt.base.errors import ExchangeError, NetworkError
    except ImportError:                              # no ccxt: no way to tell, so not a refusal
        return False
    if isinstance(e, NetworkError) or not isinstance(e, ExchangeError):
        return False
    text = str(e).lower()
    return not any(w in text for w in TRANSIENT_WORDS)


def read(path: Path) -> Dict[str, dict]:
    """{cloid: the order's record}: its open fields, its close (outcome, closed_t) if it has one. A record reopened under the same id
    (a batch leg sent again on its own after LEG_UNSENT) is open again. Lines that are not records (mainnet's header, its plain id
    lines from before 2026-11-20, a torn line) are skipped. A missing file is no records."""
    out: Dict[str, dict] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for ln in text.splitlines():
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(j, dict) or j.get("ev") not in (OPEN, CLOSE) or not j.get("c"):
            continue
        c = str(j["c"]).lower()
        if j["ev"] == OPEN:
            out[c] = {k: j.get(k) for k in ("c", "t", "coin", "side", "qty", "pass")}
        elif c in out:
            out[c].update(outcome=j.get("outcome"), closed_t=j.get("t"), via=j.get("via"))
        else:                                        # a close whose open line was compacted away or torn: known closed
            out[c] = {"c": c, "t": j.get("t"), "outcome": j.get("outcome"), "closed_t": j.get("t"), "via": j.get("via")}
    return out


def pending(path: Path) -> List[dict]:
    """The open records with no established outcome, oldest first."""
    return sorted((r for r in read(path).values() if not r.get("outcome")), key=lambda r: int(r.get("t") or 0))


def compact(path: Path, now_ms: Optional[int] = None, keep_d: float = KEEP_D, over: int = COMPACT_OVER) -> int:
    """Rewrites the testnet file without closed records older than keep_d, once more than `over` such lines have built up. Open
    records stay whatever their age. Returns the lines dropped (0 when nothing was rewritten). Not for mainnet's file:
    mainnet.sent_record keeps that one."""
    from ..fsutil import write_durable
    p = Path(path)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    floor = _ms(now_ms) - int(keep_d * 86400 * 1000)
    recs = read(p)
    old = {c for c, r in recs.items() if r.get("outcome") and int(r.get("closed_t") or r.get("t") or 0) < floor}
    keep, dropped = [], 0
    for ln in lines:
        try:
            j = json.loads(ln)
        except ValueError:
            dropped += 1
            continue
        if isinstance(j, dict) and str(j.get("c") or "").lower() in old:
            dropped += 1
            continue
        keep.append(ln)
    if dropped <= over:
        return 0
    write_durable(p, "\n".join(keep) + ("\n" if keep else ""), backup=False)
    return dropped
