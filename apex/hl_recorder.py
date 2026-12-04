"""Records what Hyperliquid does not keep for later: every trade with both wallets, best bid and offer, book depth, funding, premium and open interest.

python -m apex.hl_recorder run                 records until stopped
python -m apex.hl_recorder run --minutes 15    records for a while
python -m apex.hl_recorder costs               real cost per side against the slippage every backtest assumes

Public market data only. It has no keys and cannot place orders. Files are gzip CSV by hour, in data/hl/tape/<kind>/<YYYY-MM-DD>/<HH>.csv.gz.
Clocks: trades, bbo and book rows are stamped with the exchange's own time; ctx rows (the feed sends no time on them) with this PC's clock when read, in the
same `time` column. Connect and disconnect events go to data/hl/tape_conn/<day>.jsonl. See docs/DATA_CONTRACTS.md.
Thinned so a year stays on disk: best bid and offer at most once a second per coin, depth every 10 seconds, funding and open interest every minute. Trades are never thinned.

Disk (W62 A1). Until 2026-12-04 the recorder refused to start below 20 GB free and exited 0 with nothing written: 1,175 of 1,184 starts from
2026-11-29 wrote 0 rows, and nothing told the owner, so the 14 desk books, the tape lab and fresh_flow starved. Now:
  * MIN_FREE_GB = 3 GB is the hard floor (the PC itself misbehaves below about that; see memory note on SQLITE_FULL). Below it nothing is recorded,
    the run is SKIPPED LOUDLY: data/hl/tape_status.json (status_path: beside the tape, like tape_conn) says "skipped_low_disk" with the free figure, the log says SKIPPED, the process
    exits 3 (so the scheduled task shows a failure, not success) and apex.hl_status turns the status file into an owner alert.
  * WARN_FREE_GB = 20 GB: between the floor and this, it records and warns (status "recording_low_disk", an hl_status problem line).
  * Size-capped rotation of its own output: when the tape folder holds more than TAPE_CAP_GB (default 40 GB, about 4 months at the
    late-November rate of about 330 MB a UTC day; APEX_TAPE_CAP_GB overrides, 0 turns deletion off), whole closed UTC days are removed
    oldest first, every kind of that day together, never one of the newest TAPE_KEEP_DAYS (35) days, and only while holding the
    compactor's lock (apex.compact). Each removed day is logged and listed in the status file. Retention is therefore "the newest 40 GB,
    and at least 35 days". The tape lab keeps its own hourly state, so removing raw days does not change its panel.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import gzip
import io
import json
import os
import shutil
import sys
import time
import traceback
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.tape_io import hour_paths, read_path

from apex.compact import writer_lock
from apex.hl_status import MemoryWatch

WS_URL = "wss://api.hyperliquid.xyz/ws"
ROOT = Path("data/hl/tape")
BBO_EVERY_MS = 1_000
BOOK_EVERY_MS = 10_000
CTX_EVERY_MS = 60_000
FLUSH_S = 15
MIN_FREE_GB = 3.0             # hard floor: below it nothing is written and the run is skipped loudly (status file, log, exit 3)
WARN_FREE_GB = 20.0           # between the floor and this the recorder records and warns
TAPE_CAP_GB = 40.0            # the newest 40 GB of tape are kept (APEX_TAPE_CAP_GB overrides; 0 keeps everything)
TAPE_KEEP_DAYS = 35           # rotation never removes one of the newest 35 UTC days, whatever the cap says
ROTATE_EVERY_S = 3600
STATUS_EVERY_S = 60
SKIP_EXIT = 3                 # the process exit code of a run skipped for disk
HYPE_SPOT = "@107"           # the HYPE/USDC spot market: the hedge's most expensive side
MAX_BACKOFF_S = 60
MAX_BAD_NOTES = 20           # enough to diagnose, and a feed that changes format cannot fill the disk
REFRESH_S = 3600             # targets change daily, and a coin not on tape cannot be costed
# Idle-feed timeouts (audit of 2026-11-20). IDLE_S: no message at all for this long and the socket is dropped and opened again, logged
# ("no data for 30 seconds"); the top coins tick many times a second, so half a minute of silence is a dead or wedged feed, not a quiet
# market. REFRESH_TIMEOUT_S: the hourly coin-list look runs in a thread (hl_data.post waits on the shared rate budget and retries for
# minutes), and while it was awaited nothing read the socket, so one slow look could stop the tape with no error. It now gives up after
# this long, logs it, and the look is tried again at the next refresh; the thread is left to finish on its own.
IDLE_S = 30.0
REFRESH_TIMEOUT_S = 60.0
MAX_COINS = 200              # four subscriptions each, well inside the venue's limit per IP
BUILDER_TOP = 80             # stock, index and commodity perps: weekend_fade trades thin ones too, and those are where its cost is in doubt
LOG = Path("logs/hl_recorder.log")
LOG_MAX_BYTES = 5_000_000
DEPTH = 20                   # all the feed sends
ASSUMED_LARGE_BP, ASSUMED_SMALL_BP = 2.0, 6.0
LARGE = {"BTC", "ETH", "SOL", "XRP", "HYPE", "DOGE", "BNB", "SUI", "ZEC", "AAVE"}      # shown for reference; the tests rank by trailing volume
SIZES = (1_000.0, 10_000.0, 100_000.0)
FIELDS = {"trades": ["time", "coin", "side", "px", "sz", "tid", "buyer", "seller"],
          "bbo": ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"],
          "book": ["time", "coin", "side", "level", "px", "sz", "n"],
          "ctx": ["time", "coin", "mark", "oracle", "mid", "funding", "premium", "oi", "day_ntl"]}


def note(text: str, log: Optional[Path] = None) -> None:
    """The scheduled recorder runs under pythonw, where print goes nowhere. Without this file a death leaves no reason behind. A failure here must not stop the recording."""
    line = f"{pd.Timestamp.now(tz='UTC')} {text}"
    print(line, flush=True)
    path = Path(log or LOG)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_suffix(".log.1"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def skip_indexing(path: Path) -> bool:
    """Tell Windows Search to leave the tape alone. Files rewritten every few seconds are the worst case for an indexer, and new files inherit this from the folder."""
    if sys.platform != "win32":
        return False
    import ctypes
    NOT_CONTENT_INDEXED = 0x2000
    k = ctypes.windll.kernel32
    k.GetFileAttributesW.restype = ctypes.c_uint32
    now = k.GetFileAttributesW(str(path))
    if now == 0xFFFFFFFF:
        return False
    return bool(k.SetFileAttributesW(str(path), now | NOT_CONTENT_INDEXED))


class Tape:
    """Buffers rows and appends them to hourly files. A new gzip member per flush means a crash loses only the unflushed rows."""

    def __init__(self, root: Path = ROOT):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        skip_indexing(self.root)
        self.buf: Dict[Tuple[str, str], List[list]] = defaultdict(list)
        self.rows = 0

    def log_conn(self, event: str, recv_ms: int, detail: str = "") -> None:
        """One line for each connect and disconnect, in <tape>_conn/<UTC day>.jsonl (beside the tape, not inside it: apex.compact walks every
        folder of the tape root). recv_ms is this PC's clock. The hole is from a disconnect to the next connect, plus the seconds before it that the
        30 s silence check took to notice; apex.data_contracts reads these so research can drop the hole instead of carrying a price across it.
        A failure here must not stop the recording."""
        day = time.strftime("%Y-%m-%d", time.gmtime(recv_ms / 1000))
        d = self.root.parent / f"{self.root.name}_conn"
        try:
            d.mkdir(parents=True, exist_ok=True)
            with open(d / f"{day}.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({"event": event, "recv_ms": int(recv_ms), "detail": detail[:160]}) + "\n")
        except OSError:
            pass

    def add(self, kind: str, row: list) -> None:
        t = pd.Timestamp(row[0], unit="ms")
        self.buf[(kind, t.strftime("%Y-%m-%d/%H"))].append(row)
        self.rows += 1

    def flush(self) -> int:
        """A file that cannot be written, say one held open by a scanner, keeps its rows for the next flush. It must not stop the recording or write the others twice.
        A replayed old trade lands in a closed day. Those appends take the compactor's lock (apex.compact), and wait for the next flush while it is held."""
        n = 0
        today = time.strftime("%Y-%m-%d", time.gmtime())
        for key in list(self.buf):
            kind, stamp = key
            path = self.root / kind / f"{stamp}.csv.gz"
            try:
                with writer_lock(self.root, wait=0) if stamp[:10] < today else contextlib.nullcontext(True) as held:
                    if not held:
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    from .tape_io import ensure_clean_gzip_tail
                    tail_state = ensure_clean_gzip_tail(path)
                    if tail_state in ("salvaged", "rotated"):
                        note(f"repaired truncated gzip tail on {path} ({tail_state}) before append")
                    new = not path.exists()
                    data = io.StringIO(newline="")
                    w = csv.writer(data)
                    if new:
                        w.writerow(FIELDS[kind])
                    w.writerows(self.buf[key])
                    with open(path, "ab") as f:                # one write of one whole gzip member, so a failure leaves nothing half done
                        f.write(gzip.compress(data.getvalue().encode("utf-8")))
            except OSError as e:
                note(f"could not write {path}: {type(e).__name__}: {str(e)[:120]}. Kept {len(self.buf[key])} rows for the next flush")
                continue
            n += len(self.buf.pop(key))
        return n


class Thin:
    """At most one row per key per period, by the feed's own clock."""

    def __init__(self, every_ms: int):
        self.every, self.last = every_ms, {}

    def ok(self, key: str, t: int) -> bool:
        if t - self.last.get(key, -10 ** 15) < self.every:
            return False
        self.last[key] = t
        return True


class Recorder:
    def __init__(self, tape: Tape):
        self.tape = tape
        self.bbo, self.book, self.ctx = Thin(BBO_EVERY_MS), Thin(BOOK_EVERY_MS), Thin(CTX_EVERY_MS)

    def handle(self, msg: dict, now_ms: Optional[int] = None) -> None:
        ch, d = msg.get("channel"), msg.get("data")
        if ch == "trades":
            for x in d:
                users = x.get("users") or ["", ""]
                self.tape.add("trades", [x["time"], x["coin"], x["side"], x["px"], x["sz"], x.get("tid", ""), users[0], users[1]])
        elif ch == "bbo":
            t, (bid, ask) = d["time"], d["bbo"]
            if self.bbo.ok(d["coin"], t):
                self.tape.add("bbo", [t, d["coin"], bid["px"] if bid else "", bid["sz"] if bid else "", ask["px"] if ask else "", ask["sz"] if ask else ""])
        elif ch == "l2Book":
            t = d["time"]
            if self.book.ok(d["coin"], t):
                for side, levels in zip("BA", d["levels"]):
                    for i, lv in enumerate(levels[:DEPTH]):
                        self.tape.add("book", [t, d["coin"], side, i, lv["px"], lv["sz"], lv.get("n", "")])
        elif ch in ("activeAssetCtx", "activeSpotAssetCtx"):
            c = d["ctx"]
            t = now_ms if now_ms is not None else int(time.time() * 1000)
            if self.ctx.ok(d["coin"], t):
                self.tape.add("ctx", [t, d["coin"], c.get("markPx", ""), c.get("oraclePx", ""), c.get("midPx", ""), c.get("funding", ""), c.get("premium", ""), c.get("openInterest", ""), c.get("dayNtlVlm", "")])
        elif ch == "error":
            raise ValueError(f"venue error: {str(d)[:120]}")


def subscriptions(coins: Iterable[str]) -> List[dict]:
    out = []
    for c in coins:
        for kind in ("trades", "bbo", "l2Book", "activeAssetCtx"):
            out.append({"method": "subscribe", "subscription": {"type": kind, "coin": c}})
    return out


def builder_coins(n: int = BUILDER_TOP, fetch=None) -> List[str]:
    """The most traded markets on the xyz dex. These can only add to the tape, so a failed look must not stop the crypto recording from starting."""
    from .hl_data import post
    try:
        meta, ctx = (fetch or post)({"type": "metaAndAssetCtxs", "dex": "xyz"})
        vol = sorted(((float(x.get("dayNtlVlm") or 0), u["name"]) for u, x in zip(meta["universe"], ctx) if not u.get("isDelisted")), reverse=True)
        return [c for _, c in vol[:n]]
    except Exception as e:                                     # requests and the venue's JSON raise many types
        note(f"could not list the builder markets: {type(e).__name__}: {str(e)[:120]}")
        return []


def top_coins(n: int = 30, extra: Iterable[str] = ("HYPE", HYPE_SPOT), builders=builder_coins) -> List[str]:
    """Most traded perps now, plus whatever the book currently holds and active estate_shadow.LAB_COINS."""
    from .hl_data import post
    from .fund.estate_shadow import LAB_COINS
    meta, ctx = post({"type": "metaAndAssetCtxs"})
    listed_pairs = [(float(x.get("dayNtlVlm") or 0), u["name"]) for u, x in zip(meta["universe"], ctx) if not u.get("isDelisted")]
    vol = sorted(listed_pairs, reverse=True)
    coins = [c for _, c in vol[:n]]
    listed = {name for _, name in listed_pairs}
    lab = [c for c in LAB_COINS if c in listed]
    held: List[str] = []
    p = Path("state/fund/hl_shadow/hl_core_targets.json")
    if p.exists():
        held = list(json.loads(p.read_text(encoding="utf-8"))["binance_sleeve_perps"])
    return list(dict.fromkeys(list(extra) + held + coins + lab + builders()))      # what the book holds comes first, so a cap can only ever cut the others


class CoinWatch:
    """The coins on tape. They only grow: dropping one would break its tape, and a coin the book holds tomorrow needs today's history."""

    def __init__(self, coins: Iterable[str], fetch=None, every_s: float = REFRESH_S, cap: int = MAX_COINS, now: Optional[float] = None):
        self.coins = list(dict.fromkeys(coins))
        self.fetch, self.every_s, self.cap = fetch, every_s, cap
        self.last = time.time() if now is None else now

    def due(self, now: float) -> bool:
        return self.fetch is not None and now - self.last >= self.every_s

    def add(self, fresh: Iterable[str]) -> List[str]:
        new = [c for c in dict.fromkeys(fresh) if c not in self.coins][:max(self.cap - len(self.coins), 0)]
        self.coins += new
        return new


async def _refresh(ws, watch: CoinWatch, now: float) -> None:
    """Adds coins to the live connection, so a daily change in the book costs no gap. A failed look only waits for the next one."""
    watch.last = now
    try:                                                       # a blocking call here would stall the feed, and so would an unbounded wait
        fresh = await asyncio.wait_for(asyncio.to_thread(watch.fetch), timeout=REFRESH_TIMEOUT_S)
    except asyncio.TimeoutError:
        note(f"could not refresh the coin list: no answer in {REFRESH_TIMEOUT_S:g} s; the tape goes on and the next refresh looks again")
        return
    except Exception as e:                                     # requests and the venue's JSON raise many types
        note(f"could not refresh the coin list: {type(e).__name__}: {str(e)[:120]}")
        return
    new = watch.add(fresh)
    if new:
        note(f"added to the tape: {','.join(new)}. Now {len(watch.coins)} coins")
        for s in subscriptions(new):
            await ws.send(json.dumps(s))
            await asyncio.sleep(0.02)


def free_gb(root: Path = ROOT) -> float:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root).free / 1e9


def disk_ok(root: Path = ROOT, min_gb: float = MIN_FREE_GB) -> bool:
    return free_gb(root) >= min_gb


def disk_state(free: float, floor: float = MIN_FREE_GB, warn: float = WARN_FREE_GB) -> str:
    """'skipped_low_disk' under the floor, 'recording_low_disk' under the warning line, else 'recording'."""
    if not np.isfinite(free) or free < floor:
        return "skipped_low_disk"
    return "recording_low_disk" if free < warn else "recording"


def status_path(root: Path = ROOT) -> Path:
    """<tape>_status.json beside the tape (not inside it: apex.compact walks every folder of the tape root). A tape written elsewhere, a test's
    or the nautilus testnet tap's, keeps its own status and cannot overwrite the real one."""
    root = Path(root)
    return root.parent / f"{root.name}_status.json"


def write_status(update: dict, path: Optional[Path] = None) -> dict:
    """Merge `update` into the status file, whole-or-nothing (temp file then replace). apex.hl_status reads it. A failure must not stop the tape."""
    path = Path(path or status_path())
    try:
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(old, dict):
            old = {}
    except (OSError, ValueError):
        old = {}
    out = {**old, **update, "at": pd.Timestamp.now(tz="UTC").isoformat(), "floor_gb": MIN_FREE_GB, "warn_gb": WARN_FREE_GB}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(out, sort_keys=True), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        pass
    return out


def tape_cap_gb() -> float:
    """TAPE_CAP_GB unless APEX_TAPE_CAP_GB names another finite, non-negative figure. 0 turns deletion off."""
    raw = os.environ.get("APEX_TAPE_CAP_GB", "").strip()
    try:
        v = float(raw) if raw else TAPE_CAP_GB
    except ValueError:
        return TAPE_CAP_GB
    return v if np.isfinite(v) and v >= 0 else TAPE_CAP_GB


def _day_sizes(root: Path) -> Dict[str, int]:
    """Bytes per UTC day folder, over every kind (<root>/<kind>/<YYYY-MM-DD>/...)."""
    out: Dict[str, int] = defaultdict(int)
    for kind in Path(root).iterdir() if Path(root).exists() else ():
        if not kind.is_dir():
            continue
        for day in kind.iterdir():
            if not day.is_dir() or len(day.name) != 10:
                continue
            try:
                pd.Timestamp(day.name)
            except ValueError:
                continue
            out[day.name] += sum(f.stat().st_size for f in day.rglob("*") if f.is_file())
    return dict(out)


def rotate(root: Path = ROOT, cap_gb: Optional[float] = None, keep_days: int = TAPE_KEEP_DAYS, now: Optional[pd.Timestamp] = None,
           lock=None) -> dict:
    """Removes whole closed UTC days, oldest first, while the tape is above `cap_gb`. Never one of the newest `keep_days` days (today
    counts), and only while holding the compactor's lock; without the lock nothing is removed this time. Returns what it did."""
    cap = tape_cap_gb() if cap_gb is None else float(cap_gb)
    sizes = _day_sizes(root)
    total = sum(sizes.values())
    out = {"cap_gb": cap, "keep_days": int(keep_days), "tape_gb": round(total / 1e9, 3), "removed_days": [], "over_cap_kept": False}
    if cap <= 0 or total <= cap * 1e9:
        return out
    today = now if now is not None else pd.Timestamp.now(tz="UTC")
    if today.tzinfo is not None:
        today = today.tz_convert("UTC").tz_localize(None)
    oldest_kept = (today.floor("D") - pd.Timedelta(days=max(int(keep_days), 1) - 1)).strftime("%Y-%m-%d")
    with (lock or writer_lock)(root, wait=0) as held:
        if not held:
            out["lock_busy"] = True
            return out
        for day in sorted(sizes):
            if total <= cap * 1e9:
                break
            if day >= oldest_kept:
                out["over_cap_kept"] = True                     # the cap is too small for the days that must stay: say so, delete nothing newer
                break
            for kind in Path(root).iterdir():
                d = kind / day
                if kind.is_dir() and d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
            total -= sizes[day]
            out["removed_days"].append(day)
            note(f"rotated out tape day {day} ({sizes[day] / 1e9:.2f} GB): the tape is capped at {cap:g} GB")
    out["tape_gb"] = round(total / 1e9, 3)
    return out


async def record(coins: List[str], minutes: Optional[float] = None, tape: Optional[Tape] = None, refresh=None, every_s: float = REFRESH_S,
                 idle_s: Optional[float] = None) -> dict:
    """idle_s: IDLE_S unless a test passes its own."""
    import websockets
    idle_s = IDLE_S if idle_s is None else float(idle_s)
    tape = tape or Tape()
    rec = Recorder(tape)
    watch = CoinWatch(coins, refresh, every_s)
    stop_at = time.time() + minutes * 60 if minutes else None
    backoff, reconnects, bad = 1, 0, 0
    memory = MemoryWatch()
    status_at = rotate_at = 0.0
    warned = False

    def _disk() -> bool:
        """The floor check, with the status file kept current (at most once a minute) and a single warning per run in the warning band."""
        nonlocal status_at, warned
        ok = disk_ok(tape.root)
        now = time.time()
        if not ok or now - status_at >= STATUS_EVERY_S:
            try:
                free = free_gb(tape.root)
            except OSError:
                free = float("nan")
            state = "skipped_low_disk" if not ok else disk_state(free)
            write_status({"state": state, "free_gb": round(free, 2) if np.isfinite(free) else None, "rows": tape.rows}, status_path(tape.root))
            status_at = now
            if state == "recording_low_disk" and not warned:
                note(f"WARNING: {free:.1f} GB free, under {WARN_FREE_GB:g} GB. Recording on; the hard floor is {MIN_FREE_GB:g} GB")
                warned = True
        return ok

    def _rotate() -> None:
        nonlocal rotate_at
        now = time.time()
        if now - rotate_at < ROTATE_EVERY_S:
            return
        rotate_at = now
        try:
            r = rotate(tape.root)
        except OSError as e:                                   # a day that cannot be removed now is tried next hour
            note(f"could not rotate the tape: {type(e).__name__}: {str(e)[:120]}")
            return
        write_status({"rotation": r}, status_path(tape.root))
        if r.get("over_cap_kept"):
            note(f"WARNING: the tape is {r['tape_gb']:.1f} GB, over its {r['cap_gb']:g} GB cap, but only the newest {r['keep_days']} days are left")

    _rotate()
    while (stop_at is None or time.time() < stop_at) and _disk():
        try:
            async with websockets.connect(WS_URL, ping_interval=20, max_size=2 ** 24) as ws:
                for s in subscriptions(watch.coins):
                    await ws.send(json.dumps(s))
                    await asyncio.sleep(0.02)
                backoff, last = 1, time.time()
                tape.log_conn("connect", int(last * 1000))
                while stop_at is None or time.time() < stop_at:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=idle_s)
                    except asyncio.TimeoutError:
                        raise ConnectionError(f"no data for {idle_s:g} seconds") from None
                    try:
                        rec.handle(json.loads(raw))
                    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as e:      # one odd message from the feed must not end the tape
                        bad += 1
                        if bad <= MAX_BAD_NOTES:
                            note(f"skipped a message the recorder could not read: {type(e).__name__}: {str(e)[:80]} in {str(raw)[:160]}")
                    now = time.time()
                    memory.tick(now)
                    if watch.due(now):
                        await _refresh(ws, watch, now)
                    if now - last >= FLUSH_S:
                        tape.flush()
                        last = now
                        _rotate()
                        if not _disk():
                            break
        except (OSError, ConnectionError, websockets.WebSocketException, asyncio.IncompleteReadError) as e:   # the tape gets a gap, never a crash
            note(f"reconnecting after {type(e).__name__}: {str(e)[:120]}")
            tape.log_conn("disconnect", int(time.time() * 1000), type(e).__name__)
            tape.flush()
            reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
    tape.flush()
    out = {"rows": tape.rows, "reconnects": reconnects, "coins": len(watch.coins), "bad_messages": bad}
    if not disk_ok(tape.root):
        out["skipped_low_disk"] = True
    return out


def skip_if_no_disk(root: Path = ROOT, status: Optional[Path] = None) -> Optional[dict]:
    """Before anything else: under the hard floor the run is skipped, loudly. Returns the status written, or None when there is room.
    The status keeps `skipped_since` (first skip of the streak) and `skips_in_row`, so hl_status can say how long the tape has been lost."""
    try:
        free = free_gb(root)
    except OSError:
        free = float("nan")
    if disk_state(free) != "skipped_low_disk":
        return None
    status = Path(status or status_path(root))
    try:
        old = json.loads(status.read_text(encoding="utf-8"))
        old = old if isinstance(old, dict) else {}
    except (OSError, ValueError):
        old = {}
    streak = old.get("state") == "skipped_low_disk"
    now = pd.Timestamp.now(tz="UTC").isoformat()
    st = write_status({"state": "skipped_low_disk", "free_gb": round(free, 2) if np.isfinite(free) else None, "rows": 0,
                       "skipped_since": old.get("skipped_since", now) if streak else now,
                       "skips_in_row": int(old.get("skips_in_row", 0)) + 1 if streak else 1}, status)
    note(f"SKIPPED: {free:.1f} GB free, under the {MIN_FREE_GB:g} GB floor. Nothing recorded; tape lost since {st['skipped_since']} "
         f"({st['skips_in_row']} starts in a row). Free disk space")
    return st


def run_logged(top: int, minutes: Optional[float] = None) -> int:
    """Returns the process exit code: 0 after recording, SKIP_EXIT when the disk floor stopped the run."""
    try:
        if skip_if_no_disk() is not None:
            return SKIP_EXIT
        cs = top_coins(top)
        note(f"started, recording {len(cs)} coins")
        out = asyncio.run(record(cs, minutes, refresh=lambda: top_coins(top)))
        note(f"finished {json.dumps(out)}")
        if out.get("skipped_low_disk"):
            skip_if_no_disk()
            return SKIP_EXIT
        write_status({"state": "finished", "rows": out["rows"], "skipped_since": None, "skips_in_row": 0})
        return 0
    except BaseException as e:                             # including Ctrl-C and SystemExit: the reason it ended is what this log is for
        note(f"stopped by {type(e).__name__}: {str(e)[:200]}\n{traceback.format_exc()[-1500:]}")
        raise


def walk_cost_bp(levels: List[Tuple[float, float]], mid: float, usd: float) -> float:
    """Cost of taking `usd` from one side of the book, over the mid, in bp. NaN if the recorded depth is too thin to fill it, which must not read as cheap."""
    left, paid, got = usd, 0.0, 0.0
    for px, sz in levels:
        take = min(left, px * sz)
        paid += take
        got += take / px
        left -= take
        if left <= 1e-9:
            return abs(paid / got / mid - 1) * 1e4
    return float("nan")


def read_tape(kind: str, root: Path = ROOT) -> pd.DataFrame:
    files = hour_paths(root, kind)
    if not files:
        return pd.DataFrame(columns=FIELDS[kind])
    d = pd.concat([read_path(f) for f in files], ignore_index=True)
    if kind == "trades":                 # each connection replays recent trades, and counting them twice would flatter any fill estimate
        d = d.drop_duplicates(subset=["coin", "tid"], keep="first")
    return d


def costs(root: Path = ROOT) -> pd.DataFrame:
    """Real cost per side at each size from the recorded depth, median over snapshots, with the 95th percentile for the largest."""
    b = read_tape("book", root)
    rows = []
    for coin, g in b.groupby("coin"):
        out: Dict[float, list] = {s: [] for s in SIZES}
        snaps = 0
        for _, snap in g.groupby("time"):
            bid = snap[snap["side"] == "B"].sort_values("level")
            ask = snap[snap["side"] == "A"].sort_values("level")
            if not len(bid) or not len(ask):
                continue
            mid = (bid["px"].iloc[0] + ask["px"].iloc[0]) / 2
            snaps += 1
            for s in SIZES:
                out[s].append(walk_cost_bp(list(zip(ask["px"], ask["sz"])), mid, s))
        row = {"coin": coin, "snapshots": snaps}
        for s in SIZES:
            v = np.array(out[s], dtype=float)
            label = f"{int(s / 1000)}k"
            row[f"bp_{label}"] = float(np.nanmedian(v)) if np.isfinite(v).any() else float("nan")
            row[f"p95_{label}"] = float(np.nanpercentile(v, 95)) if np.isfinite(v).any() else float("nan")
            row[f"too_thin_{label}"] = float(np.isnan(v).mean()) if len(v) else float("nan")
        rows.append(row)
    return pd.DataFrame(rows).set_index("coin") if rows else pd.DataFrame()


def report_costs(root: Path = ROOT) -> None:
    t = costs(root)
    if not len(t):
        print("nothing recorded yet")
        return
    print(t.sort_values("bp_10k").round(2).to_string())
    for label in ("1k", "10k", "100k"):
        print(f"median across coins at ${label}: {t[f'bp_{label}'].median():.2f} bp per side, worst {t[f'bp_{label}'].max():.2f}, coins too thin to fill in recorded depth over half the time {int((t[f'too_thin_{label}'] > .5).sum())}")
    print(f"assumed in the backtests: {ASSUMED_LARGE_BP} bp large coins, {ASSUMED_SMALL_BP} bp small coins")


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["run", "costs"])
    a.add_argument("--minutes", type=float)
    a.add_argument("--top", type=int, default=30)
    x = a.parse_args()
    if x.what == "costs":
        report_costs()
    else:
        sys.exit(run_logged(x.top, x.minutes))
