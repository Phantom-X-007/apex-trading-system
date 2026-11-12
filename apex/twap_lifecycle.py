"""Native TWAP lifecycle, forward only (HL_EDGE section 51, registered 2026-11-11).

Poll at most 40 wallets discovered by declared_flow hourly, oldest successful poll
first. Archive native twapHistory responses including actual executed size. No
absence is a cancellation. The separate twap_abort daily paper signal fades the
signed *unfilled* quantity in terminated/stopped/error events during the trailing
24h, divided by fully recorded 24h taker volume. Native event time AND local poll
completion must precede the reading; history predating this recorder is excluded.
Only nonzero observed crypto coin flows are supplied (12 needed by desk_books).
Latest cycle must be <=2h old, with >=1 success and no failed/malformed responses.
This is a bounded monitored cohort, never claimed to represent all venue flow.
The old declared-flow designs are unchanged. Same desk clock, band, 7bp cost and
funding; no orders, no backfill. Four looks bring total reads to 1200, t>=3.9 and
positive halves. Figures before days 28/56/112/182 are not evidence.

Storage (operations only, nothing scored changes):
  raw/<poll>.jsonl.gz     one gzip file per poll, published whole (temp, fsync,
                          rename). A wallet's response is stored in full unless
                          it is byte-identical to that wallet's last stored one;
                          then a stub carries its SHA-256 and where the full
                          copy is. Every response seen keeps its SHA-256 and time.
  events/<poll>.jsonl.gz  the validated events that poll added, published whole.
  polls.jsonl             one appended line per poll, as before.
  index.sqlite            derived only, rebuildable from the files above: event
                          keys (dedup), each wallet's last stored response hash,
                          and the terminal events since recorder start (the only
                          rows the signal can use), with their order of record.
Readers use the index for indexed files and parse only files not yet indexed, so
a tick's cost no longer grows with the size of the archive.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import math
import re
import sqlite3
import time
import shutil
import tempfile
import zlib
from pathlib import Path
from typing import Callable, Iterable, Optional

import pandas as pd
import requests

from . import declared_flow, http_keepalive

STATE = Path("state/twap_lifecycle")
INFO = "https://api.hyperliquid.xyz/info"
MAX_USERS = 40
MAX_AGE_H = 2
TERMINAL = {"terminated", "stopped", "error"}
STATUSES = TERMINAL | {"finished", "activated", "waitingForTrigger"}
KINDS = ("raw", "events")
INDEX = "index.sqlite"
LEGACY = "00000000T000000000000-legacy"     # name of migrated pre-compaction archives; sorts first
SIGNAL_FIELDS = ("key", "status", "coin", "event", "seen", "available_at", "side", "size", "executed")


def utc(value=None) -> pd.Timestamp:
    t = pd.Timestamp.now(tz="UTC") if value is None else pd.Timestamp(value)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


class JournalCorruption(ValueError):
    """A complete malformed record must remain visible and block new collection."""


# ---------------------------------------------------------------- flat journal (polls.jsonl)

_FLAT_CACHE: dict = {}


def _read_archive(path: Path, recover: bool = False) -> tuple[list[dict], bool]:
    """Parse a flat JSONL journal. Memoised per process by size and mtime unless recovering."""
    if not path.exists():
        return [], False
    st = path.stat()
    stamp = (st.st_size, st.st_mtime_ns)
    cached = _FLAT_CACHE.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1], False
    data = path.read_bytes()
    lines = data.splitlines(keepends=True)
    rows, offset = [], 0
    for number, line in enumerate(lines, 1):
        if line.strip():
            try:
                row = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeError) as e:
                if recover and number == len(lines) and not line.endswith(b"\n"):
                    # Archive the whole damaged file before changing only its
                    # unterminated tail. The valid prefix retains identical bytes.
                    quarantine = path.parent / "quarantine"
                    quarantine.mkdir(exist_ok=True)
                    backup = quarantine / f"{path.stem}-{time.time_ns()}.jsonl"
                    shutil.copyfile(path, backup)
                    with backup.open("ab") as saved:
                        saved.flush()
                        os.fsync(saved.fileno())
                    with path.open("r+b") as f:
                        f.truncate(offset)
                        f.flush()
                        os.fsync(f.fileno())
                    _FLAT_CACHE.pop(str(path), None)
                    return rows, True
                raise JournalCorruption(f"corrupt TWAP {path.stem} archive at line {number}") from e
            if not isinstance(row, dict):
                raise JournalCorruption(f"corrupt TWAP {path.stem} archive at line {number}: record is not an object")
            rows.append(row)
        offset += len(line)
    if len(data) == st.st_size:
        _FLAT_CACHE[str(path)] = (stamp, rows)
    return rows, False


def append(state, kind, rows):
    text = "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows)
    if not text:
        return
    path = Path(state) / f"{kind}.jsonl"
    separator = False
    if path.exists() and path.stat().st_size:
        with path.open("rb") as previous:
            previous.seek(-1, 2)
            separator = previous.read(1) != b"\n"
    with path.open("a", encoding="utf-8", newline="\n") as f:
        if separator:
            f.write("\n")
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


# ---------------------------------------------------------------- per-poll segments

def _segments(state: Path, kind: str) -> list[str]:
    d = Path(state) / kind
    return sorted(p.name for p in d.glob("*.jsonl.gz")) if d.is_dir() else []


def read_segment(path: Path) -> list[dict]:
    """A published segment is whole or absent; anything unreadable is corruption, never skipped."""
    try:
        data = gzip.decompress(Path(path).read_bytes())
        rows = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
    except (OSError, EOFError, zlib.error, ValueError, UnicodeError) as e:
        raise JournalCorruption(f"corrupt TWAP segment {Path(path).parent.name}/{Path(path).name}") from e
    if not all(isinstance(r, dict) for r in rows):
        raise JournalCorruption(f"corrupt TWAP segment {Path(path).parent.name}/{Path(path).name}: record is not an object")
    return rows


def _publish_segment(state: Path, kind: str, name: str, rows: Optional[list[dict]] = None, data: Optional[bytes] = None) -> Optional[str]:
    """Write a whole segment to a temporary file, fsync, verify, then rename into place.

    A crash leaves either no segment or a complete one (plus an ignored *.tmp); an
    existing segment is never replaced."""
    if data is None:
        data = "".join(json.dumps(r, allow_nan=False) + "\n" for r in rows or []).encode("utf-8")
    if not data:
        return None
    directory = Path(state) / kind
    directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    temp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as f:
            with gzip.GzipFile(filename="", mode="wb", fileobj=f, compresslevel=6, mtime=0) as g:
                g.write(data)
            f.flush()
            os.fsync(f.fileno())
        if gzip.decompress(temp.read_bytes()) != data:
            raise OSError("TWAP segment did not read back identically")
        n = 0
        while True:
            final = directory / (f"{name}-{n}.jsonl.gz" if n else f"{name}.jsonl.gz")
            if final.exists():
                n += 1
                continue
            try:
                if os.name == "nt":
                    os.rename(temp, final)              # refuses to replace an existing file
                else:
                    os.link(temp, final)                # exclusive: never replaces
            except FileExistsError:
                n += 1
                continue
            break
        if os.name != "nt":
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        return final.name
    finally:
        temp.unlink(missing_ok=True)


def response_text(rows) -> str:
    """The exact serialisation archived (and hashed) for a twapHistory response."""
    return json.dumps(rows, allow_nan=False)


def expand_raw(state: Path = STATE) -> Iterable[dict]:
    """Every archived response in order of record as {"user","seen","response"}, stubs resolved."""
    last = {}       # each wallet's latest full response in this pass
    for name in _segments(state, "raw"):
        for r in read_segment(Path(state) / "raw" / name):
            if "response" in r:
                rows = r["response"]
            elif last.get(r["user"], ("",))[0] == r["sha256"]:
                rows = last[r["user"]][1]
            else:      # look the full copy up where the stub says it is
                rows = next(x["response"] for x in read_segment(Path(state) / "raw" / r["same_as"])
                            if x["user"] == r["user"] and x.get("sha256") == r["sha256"] and "response" in x)
            if hashlib.sha256(response_text(rows).encode("utf-8")).hexdigest() != r["sha256"]:
                raise JournalCorruption(f"TWAP raw response hash mismatch in {name}")
            last[r["user"]] = (r["sha256"], rows)
            yield {"user": r["user"], "seen": r["seen"], "response": rows}


# ---------------------------------------------------------------- derived index

def _connect(state: Path, write: bool) -> Optional[sqlite3.Connection]:
    path = Path(state) / INDEX
    if write:
        db = sqlite3.connect(path, timeout=60, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS files(kind TEXT, name TEXT, PRIMARY KEY(kind, name)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS wallet_keys(user TEXT PRIMARY KEY, n INTEGER, keys BLOB) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS heads(user TEXT PRIMARY KEY, sha256 TEXT, file TEXT) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS signal(seq INTEGER PRIMARY KEY, event_ns INTEGER, row TEXT);
            CREATE INDEX IF NOT EXISTS signal_event ON signal(event_ns);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER) WITHOUT ROWID;
        """)
        return db
    if not path.exists():
        return None
    # Readers never write, but a read-write handle lets SQLite roll back a hot journal left by a
    # writer that crashed mid-transaction, instead of refusing to read until the next poll.
    return sqlite3.connect(path, timeout=60, isolation_level=None)


def _pending(state: Path, indexed: set, kind: str) -> list[str]:
    """Segments on disk not yet in the index; an indexed segment missing from disk is corruption.
    List the disk only AFTER reading the index: a segment is published before it is indexed."""
    on_disk = _segments(state, kind)
    if indexed - set(on_disk):
        raise JournalCorruption(f"TWAP lifecycle index names missing {kind} segments")
    return [n for n in on_disk if n not in indexed]


def _snapshot(state: Path, lo: Optional[pd.Timestamp] = None, hi: Optional[pd.Timestamp] = None):
    """One consistent read of the index: indexed segment names, event count, and the indexed
    terminal rows with lo <= event <= hi in order of record. Then the segments still pending."""
    state = Path(state)
    indexed, count, rows = {k: set() for k in KINDS}, 0, []
    if (state / INDEX).exists():
        with contextlib.closing(_connect(state, write=False)) as db:
            try:
                db.execute("BEGIN")          # a read transaction: the writer cannot commit in between
                for kind, name in db.execute("SELECT kind, name FROM files"):
                    indexed.setdefault(kind, set()).add(name)
                row = db.execute("SELECT v FROM meta WHERE k='events'").fetchone()
                count = row[0] if row else 0
                if lo is not None:
                    rows = [json.loads(t) for (t,) in db.execute(
                        "SELECT row FROM signal WHERE event_ns BETWEEN ? AND ? ORDER BY seq", (lo.value, hi.value))]
                db.execute("COMMIT")
            except sqlite3.Error as e:
                raise JournalCorruption("corrupt TWAP lifecycle index") from e
    pending = {k: _pending(state, indexed[k], k) for k in KINDS}
    return pending, count, rows


def _signal_row(r: dict, start: pd.Timestamp) -> Optional[dict]:
    """Rows the signal could ever use: terminal status at or after recorder start. All
    other conditions are re-applied verbatim when the signal is read."""
    if r.get("status") in TERMINAL and start <= utc(r["event"]):
        return {k: r.get(k) for k in SIGNAL_FIELDS if k in r}
    return None


def _index_segment(db: sqlite3.Connection, state: Path, kind: str, name: str, rows: list[dict], start):
    """Add one published segment to the index in a single transaction."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if kind == "events":
            (seq,) = db.execute("SELECT COALESCE((SELECT v FROM meta WHERE k='events'), 0)").fetchone()
            by_user: dict = {}
            for r in rows:
                if "key" in r:
                    by_user.setdefault(str(r.get("user", r["key"].split(":", 1)[0])), set()).add(r["key"])
            for user, new_keys in by_user.items():
                merged = _wallet_keys(db, user) | new_keys
                db.execute("INSERT OR REPLACE INTO wallet_keys VALUES (?, ?, ?)",
                           (user, len(merged), zlib.compress("\n".join(sorted(merged)).encode("utf-8"), 6)))
            sig = []
            for r in rows:
                s = _signal_row(r, start)
                if s is not None:
                    sig.append((seq, utc(r["event"]).value, json.dumps(s, allow_nan=False)))
                seq += 1
            db.executemany("INSERT INTO signal VALUES (?, ?, ?)", sig)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('events', ?)", (seq,))
        else:
            db.executemany("INSERT OR REPLACE INTO heads VALUES (?, ?, ?)",
                           [(r["user"], r["sha256"], name) for r in rows if "response" in r])
        db.execute("INSERT INTO files VALUES (?, ?)", (kind, name))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def _catch_up(db: sqlite3.Connection, state: Path):
    """Writer only, under the poll lock: index segments published but not indexed (after a crash, or
    a deleted index). Segments are indexed in name order, the order readers assume."""
    start = _registry_start(state)
    for kind in KINDS:
        indexed = {n for (n,) in db.execute("SELECT name FROM files WHERE kind=?", (kind,))}
        for name in _pending(state, indexed, kind):
            _index_segment(db, state, kind, name, read_segment(Path(state) / kind / name), start)


def _check_layout(state: Path):
    legacy = [k for k in KINDS if (Path(state) / f"{k}.jsonl").exists()]
    if legacy:
        raise JournalCorruption(f"unmigrated flat TWAP archive ({', '.join(legacy)}.jsonl); run twap_lifecycle.migrate_legacy")


def _terminal_rows(state: Path, lo: pd.Timestamp, hi: pd.Timestamp) -> list[dict]:
    """Indexed terminal rows with lo <= event <= hi in order of record, then the same rows of any
    unindexed segment. A superset: callers apply the signal predicate unchanged."""
    state = Path(state)
    _check_layout(state)
    start = _registry_start(state)
    pending, _, rows = _snapshot(state, lo, hi)
    for name in pending["events"]:
        for r in read_segment(state / "events" / name):
            s = _signal_row(r, start)
            if s is not None and lo <= utc(r["event"]) <= hi:
                rows.append(s)
    return rows


def _validate(state: Path) -> int:
    """Cheap readability check for readers: registry, polls, index, and unindexed segments. Returns
    the number of archived events."""
    state = Path(state)
    _check_layout(state)
    if (state / "registry.json").exists():
        _registry_start(state)
    load(state, "polls")
    pending, count, _ = _snapshot(state)
    for kind in KINDS:
        for name in pending[kind]:
            n = len(read_segment(state / kind / name))
            count += n if kind == "events" else 0
    return count


def load(state: Path = STATE, kind: str = "events") -> list[dict]:
    """Whole record of one kind (audit/tests). polls is memoised; raw/events read every segment."""
    state = Path(state)
    if kind in KINDS:
        return [r for name in _segments(state, kind) for r in read_segment(state / kind / name)]
    return [dict(r) for r in _read_archive(state / f"{kind}.jsonl")[0]]


# ---------------------------------------------------------------- recorder

def _registry_start(state: Path) -> pd.Timestamp:
    try:
        value = json.loads((Path(state) / "registry.json").read_text(encoding="utf-8"))
        started = utc(value["started"])
        if pd.isna(started) or value["design"] != "HL_EDGE section 51":
            raise ValueError("invalid registry")
        return started
    except (ValueError, KeyError, TypeError, OSError) as e:
        raise JournalCorruption("corrupt TWAP recorder registry") from e


def _publish_registry(state: Path, started: pd.Timestamp):
    registry = state / "registry.json"
    if not registry.exists():
        fd, temporary = tempfile.mkstemp(dir=state, suffix=".tmp")
        temp = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"started": str(started), "design": "HL_EDGE section 51"}, f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(temp, registry)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    _registry_start(state)


def fetch_history(user: str) -> list[dict]:
    time.sleep(1.1)  # info history request weight: leave headroom below 1200/minute
    r = http_keepalive.post(INFO, json={"type": "twapHistory", "user": user}, timeout=10)    # requests.post on a kept-alive connection
    r.raise_for_status()
    result = r.json()
    if not isinstance(result, list):
        raise ValueError("twapHistory response is not a list")
    return result


def parse(row: dict, user: str, seen: pd.Timestamp) -> Optional[dict]:
    """Validate documented native fields; no status is guessed from disappearing orders."""
    s, status = row["state"], row["status"]["status"]
    if status not in STATUSES or s["side"] not in {"A", "B"}:
        raise ValueError("unknown TWAP status or side")
    size, executed, notional = (float(s[k]) for k in ("sz", "executedSz", "executedNtl"))
    if not all(math.isfinite(x) and x >= 0 for x in (size, executed, notional)) or executed > size:
        raise ValueError("invalid TWAP quantities")
    stamp = float(row["time"])
    event_at = pd.Timestamp(stamp, unit="ms" if stamp >= 100_000_000_000 else "s")
    start_ms = int(s["timestamp"])
    if event_at > seen or s.get("reduceOnly") or str(s["coin"]).startswith("@"):
        return None
    identity = str(row.get("twapId", f"{start_ms}:{s['coin']}:{s['side']}"))
    return dict(key=f"{user}:{identity}:{status}:{event_at.isoformat()}", user=user,
                twap_id=identity, coin=str(s["coin"]), status=status, event=str(event_at), seen=str(seen),
                side=1 if s["side"] == "B" else -1, size=size, executed=executed,
                executed_notional=notional, start_ms=start_ms)


def _wallet_keys(db: sqlite3.Connection, user: str) -> set:
    """Every event key ever archived for one wallet. Keys begin with the wallet, so dedup by
    key across the whole archive is the same as dedup within the wallet's own keys."""
    row = db.execute("SELECT keys FROM wallet_keys WHERE user=?", (user,)).fetchone()
    return set(zlib.decompress(row[0]).decode("utf-8").split("\n")) if row and row[0] else set()


def _record(state: Path = STATE, users=None, fetch: Callable = fetch_history, clock: Callable = utc) -> dict:
    """Append immutable native observations, with availability timed AFTER each response."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    started = utc(clock())
    _publish_registry(state, started)
    _check_layout(state)
    if users is None:
        d = declared_flow.load()
        users = d["user"].dropna().tolist() if len(d) else []
    users = sorted({str(u).lower() for u in users if re.fullmatch(r"0x[0-9a-fA-F]{40}", str(u))})
    old = load(state, "polls")
    if any(p["wallets"] and utc(p["started"]).floor("h") == started.floor("h") for p in old):
        return {"status": "already polled this hour", "polled": 0, "discovered": len(users), "new": 0, "failed": 0}
    last = {r["user"]: p["completed"] for p in old for r in p["wallets"] if r["ok"]}
    selected = sorted(users, key=lambda u: (last.get(u, ""), u))[:MAX_USERS]
    name = started.strftime("%Y%m%dT%H%M%S%f")
    start = _registry_start(state)
    with contextlib.closing(_connect(state, write=True)) as db:
        _catch_up(db, state)
        heads = {u: (h, f) for u, h, f in db.execute("SELECT user, sha256, file FROM heads")}
        added, results, raw, keys = [], [], [], set()
        raw_name = None
        try:
            for user in selected:
                try:
                    rows = fetch(user)
                    seen = utc(clock())
                    if not isinstance(rows, list):
                        raise ValueError("twapHistory response is not a list")
                    text = response_text(rows)
                    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    record = {"user": user, "seen": str(seen), "sha256": sha, "n": len(rows)}
                    if heads.get(user, ("", ""))[0] == sha:
                        record["same_as"] = heads[user][1]       # byte-identical to the stored full copy there
                    else:
                        record["response"] = rows
                    raw.append(record)
                    parsed = [parse(r, user, seen) for r in rows]
                    fresh = [r for r in parsed if r is not None]
                    known = _wallet_keys(db, user) if fresh else set()
                    for r in fresh:
                        if r["key"] not in keys and r["key"] not in known:
                            added.append(r)
                            keys.add(r["key"])
                    results.append({"user": user, "ok": True})
                except (requests.RequestException, ValueError, KeyError, TypeError, OverflowError, TimeoutError) as e:
                    results.append({"user": user, "ok": False, "error": f"{type(e).__name__}: {e}"[:160]})
                    # One failure already makes this batch unavailable; a rate limit or an
                    # unreachable venue would only add requests or 10 s timeouts per wallet.
                    if (getattr(getattr(e, "response", None), "status_code", None) == 429
                            or isinstance(e, (requests.ConnectionError, requests.Timeout, TimeoutError))):
                        break
        finally:
            # Responses already fetched are archived even if the poll dies here.
            raw_name = _publish_segment(state, "raw", name, raw)
        if raw_name:
            _index_segment(db, state, "raw", raw_name, raw, start)
        completed = utc(clock())
        for observation in added:
            observation["available_at"] = str(completed)
        events_name = _publish_segment(state, "events", name, added)
        if events_name:
            _index_segment(db, state, "events", events_name, added, start)
    failed = sum(not r["ok"] for r in results)
    poll = {"started": str(started), "completed": str(completed), "wallets": results,
            "discovered": len(users), "new": len(added), "failed": failed, "raw": raw_name, "events": events_name}
    append(state, "polls", [poll])
    return {"status": "partial" if failed else ("ok" if results else "no wallets"),
            "polled": len(results), "discovered": len(users), "new": len(added), "failed": failed}


@contextlib.contextmanager
def poll_lock(state: Path = STATE):
    """Nonblocking OS lock on poll.lock: yields True if held, False if another poll holds it."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    with (state / "poll.lock").open("a+b") as lock:
        lock.seek(0, 2)
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def record(state: Path = STATE, users=None, fetch: Callable = fetch_history, clock: Callable = utc) -> dict:
    """Nonblocking OS lock: overlapping ticks cannot append duplicate observations."""
    state = Path(state)
    with poll_lock(state) as held:
        if not held:
            return {"status": "poll already running", "polled": 0, "new": 0, "failed": 0}
        _, repaired = _read_archive(state / "polls.jsonl", recover=True)
        result = _record(state, users, fetch, clock)
        if repaired:
            result["recovered"] = ["polls"]
        return result


def migrate_legacy(state: Path = STATE, keep: Optional[Path] = None) -> dict:
    """Move a flat raw.jsonl/events.jsonl archive into the segment layout, under the poll lock.

    The new layout is built in <state>/compact_staging and verified to reproduce the flat
    files exactly (every raw line byte for byte from the new records, the events bytes
    verbatim) and indexed; only then is it moved into place and the flat files moved, never
    deleted, to `keep` (default <state>_before_compact). A failed check leaves the store as
    it was, plus the staging folder for inspection."""
    state = Path(state)
    keep = Path(keep) if keep is not None else state.parent / f"{state.name}_before_compact"
    with poll_lock(state) as held:
        if not held:
            return {"status": "poll already running"}
        flat = {k: state / f"{k}.jsonl" for k in KINDS if (state / f"{k}.jsonl").exists()}
        if not flat:
            return {"status": "nothing to migrate"}
        if any(_segments(state, k) for k in KINDS) or (state / INDEX).exists():
            raise JournalCorruption("segment layout already present; refusing to merge a flat archive into it")
        if any((keep / p.name).exists() for p in flat.values()):
            raise JournalCorruption(f"{keep} already holds a flat archive; refusing to overwrite a kept original")
        _registry_start(state)
        out = {"status": "migrated"}
        sizes = {k: p.stat().st_size for k, p in flat.items()}
        for k, p in flat.items():
            data = p.read_bytes()
            if data and not data.endswith(b"\n") or any(not l.strip() for l in data.splitlines()):
                raise JournalCorruption(f"{k} archive has an unterminated tail or blank line; recover it before migrating")
        del data
        # Build and verify everything in a staging folder; move it into place only when all checks pass.
        final = state
        state = final / "compact_staging"
        if state.exists():
            state.rename(final / f"compact_staging-failed-{time.time_ns()}")
        state.mkdir()
        shutil.copyfile(final / "registry.json", state / "registry.json")
        if "raw" in flat:
            src = flat["raw"].read_bytes()
            recs, heads = [], {}
            for line in src.splitlines(keepends=True):
                r = json.loads(line)
                text = response_text(r["response"])
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                rec = {"user": r["user"], "seen": r["seen"], "sha256": sha, "n": len(r["response"])}
                if heads.get(r["user"]) == sha:
                    rec["same_as"] = f"{LEGACY}.jsonl.gz"
                else:
                    rec["response"] = r["response"]
                    heads[r["user"]] = sha
                eol = b"\r\n" if line.endswith(b"\r\n") else b"\n"
                if eol == b"\r\n":
                    rec["crlf"] = True           # early lines were written with Windows line ends
                if json.dumps({"user": r["user"], "seen": r["seen"], "response": r["response"]}, allow_nan=False).encode("utf-8") + eol != line:
                    raise JournalCorruption("raw line does not round-trip; migration refused")
                recs.append(rec)
            name = _publish_segment(state, "raw", LEGACY, recs)
            stored = read_segment(state / "raw" / name)
            rebuilt = b"".join(json.dumps(x, allow_nan=False).encode("utf-8") + (b"\r\n" if s.get("crlf") else b"\n")
                               for x, s in zip(expand_raw(state), stored))
            if rebuilt != src:
                raise JournalCorruption("migrated raw archive does not reproduce the original")
            del rebuilt, stored, src
            out["raw"] = {"segment": name, "records": len(recs), "full": sum("response" in x for x in recs),
                          "identical_stubs": sum("same_as" in x for x in recs), "bytes_before": sizes["raw"],
                          "bytes_after": (state / "raw" / name).stat().st_size}
            del recs
        if "events" in flat:
            src = flat["events"].read_bytes()
            name = _publish_segment(state, "events", LEGACY, data=src)     # the original bytes, compressed
            if gzip.decompress((state / "events" / name).read_bytes()) != src:
                raise JournalCorruption("migrated events archive does not reproduce the original bytes")
            out["events"] = {"segment": name, "records": len(src.splitlines()), "bytes_before": sizes["events"],
                             "bytes_after": (state / "events" / name).stat().st_size, "byte_identical": True}
            del src
        with contextlib.closing(_connect(state, write=True)) as db:
            _catch_up(db, state)
            out["index_events"] = db.execute("SELECT COALESCE((SELECT v FROM meta WHERE k='events'), 0)").fetchone()[0]
            out["index_keys"] = db.execute("SELECT COALESCE(SUM(n), 0) FROM wallet_keys").fetchone()[0]
            out["index_signal_rows"] = db.execute("SELECT COUNT(*) FROM signal").fetchone()[0]
        out["index_bytes"] = (state / INDEX).stat().st_size
        # Flat files out first (a reader holding one open makes this fail, and it is undone), then
        # the verified layout in. Never both layouts, never neither, unless a rename fails halfway.
        keep.mkdir(parents=True, exist_ok=True)
        moved = []
        try:
            for k, p in flat.items():
                target = keep / p.name
                if target.exists():
                    raise JournalCorruption(f"{target} already exists; refusing to overwrite a kept original")
                os.rename(p, target)
                moved.append((p, target))
        except BaseException:
            for p, target in reversed(moved):
                os.rename(target, p)
            raise
        for name in (*KINDS, INDEX):
            if (state / name).exists():
                (state / name).rename(final / name)
        (state / "registry.json").unlink()        # a copy made above; the original never moved
        state.rmdir()
        out["kept"] = str(keep)
        return out


def available(state: Path, at: pd.Timestamp) -> bool:
    at = utc(at)
    polls = [p for p in load(state, "polls") if utc(p["completed"]) <= at]
    if not polls:
        return False
    p = polls[-1]
    try:
        _registry_start(state)
        _validate(state)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return False
    return bool(p["wallets"] and not p["failed"] and at - utc(p["completed"]) <= pd.Timedelta(hours=MAX_AGE_H))


def abandoned(state: Path, at: pd.Timestamp) -> pd.Series:
    """Signed abandoned units known at `at`; unavailable coverage returns no signal."""
    at = utc(at)
    if not available(state, at):
        return pd.Series(dtype=float)
    polls = [p for p in load(state, "polls") if utc(p["completed"]) <= at]
    if not polls:
        return pd.Series(dtype=float)
    latest = polls[-1]
    if not latest["wallets"] or latest["failed"] or at - utc(latest["completed"]) > pd.Timedelta(hours=MAX_AGE_H):
        return pd.Series(dtype=float)
    start = _registry_start(state)
    amounts = {}
    for r in _terminal_rows(state, at - pd.Timedelta(hours=24), at):
        if r["status"] in TERMINAL and start <= utc(r["event"]) <= at and utc(r["event"]) > at - pd.Timedelta(hours=24) and utc(r["seen"]) <= at and r.get("available_at") is not None and utc(r["available_at"]) <= at:
            coin = r["coin"]
            if not coin.startswith("@") and ":" not in coin:
                amounts[coin] = amounts.get(coin, 0.) - r["side"] * (r["size"] - r["executed"])
    return pd.Series({c: x for c, x in amounts.items() if x != 0}, dtype=float)


def signal(row: pd.Timestamp, p: dict, state: Path = STATE, value_at_mid: bool = True) -> pd.Series:
    """Known abandoned units over fully observed volume.

    Standalone readings may use the hourly close. The daily desk requests units
    with value_at_mid=False, then values them at its actual decision-time mids.
    """
    row = utc(row)
    units = abandoned(state, row + pd.Timedelta(hours=1))
    idx = pd.date_range(row - pd.Timedelta(hours=23), row, freq="h")
    volume = p["ntl"].reindex(index=idx).sum(min_count=24)
    if row not in p["mid_close"].index:
        return pd.Series(dtype=float)
    values = units / volume.where(volume > 0)
    if value_at_mid:
        values = values * p["mid_close"].loc[row]
    return values.replace([float("inf"), -float("inf")], float("nan")).dropna()


def _health(state: Path = STATE, now=None) -> list[str]:
    """Operational alerts only: aggregate counts, never wallet-level exception text."""
    _validate(state)
    polls = load(state, "polls")
    if not polls:
        return ["TWAP lifecycle awaiting first native poll; twap_abort cannot decide."]
    p = polls[-1]
    issues = []
    if p["failed"]:
        issues.append(f"TWAP lifecycle failed {p['failed']}/{len(p['wallets'])} public wallet polls; retry next hour; twap_abort unavailable.")
    if not p["wallets"]:
        issues.append("TWAP lifecycle has no discovered wallets; check declared-flow recording.")
    age = (utc(now) - utc(p["completed"])).total_seconds() / 3600
    if age > MAX_AGE_H:
        issues.append(f"TWAP lifecycle stale ({age:.1f}h); check hourly recording; twap_abort unavailable.")
    if list((Path(state) / "quarantine").glob("*.jsonl")):
        issues.append("TWAP lifecycle recovered an incomplete archive tail; original retained in quarantine for review.")
    return issues


def health(state: Path = STATE, now=None) -> list[str]:
    try:
        return _health(state, now)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return ["TWAP lifecycle storage corrupt or unreadable; collection/signals blocked; inspect local archive and registry."]


def _status_line(state: Path = STATE) -> str:
    polls = load(state, "polls")
    if not polls:
        return "TWAP lifecycle: awaiting first native poll (paper only)."
    p = polls[-1]
    ok = sum(r["ok"] for r in p["wallets"])
    age = max(0., (utc() - utc(p["completed"])).total_seconds() / 3600)
    return (f"TWAP lifecycle: {_validate(state)} events archived; latest {p['completed']}, "
            f"{ok}/{p['discovered']} wallets read, failed {p['failed']}; age {age:.1f}h. "
            "Monitored cohort only; twap_abort needs 12 nonzero coins, no evidence yet.")


def status_line(state: Path = STATE) -> str:
    try:
        problems = health(state)
        if any("corrupt" in p for p in problems):
            return problems[0]
        return _status_line(state)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return "TWAP lifecycle storage corrupt or unreadable; source unavailable."


if __name__ == "__main__":
    print(json.dumps(record()))
    print(status_line())
