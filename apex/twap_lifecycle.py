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
"""
from __future__ import annotations

import json
import os
import math
import re
import time
import shutil
import tempfile
from pathlib import Path
from typing import Callable, Optional

import pandas as pd
import requests

from . import declared_flow, http_keepalive

STATE = Path("state/twap_lifecycle")
INFO = "https://api.hyperliquid.xyz/info"
MAX_USERS = 40
MAX_AGE_H = 2
TERMINAL = {"terminated", "stopped", "error"}
STATUSES = TERMINAL | {"finished", "activated", "waitingForTrigger"}


def utc(value=None) -> pd.Timestamp:
    t = pd.Timestamp.now(tz="UTC") if value is None else pd.Timestamp(value)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


class JournalCorruption(ValueError):
    """A complete malformed record must remain visible and block new collection."""


def _read_archive(path: Path, recover: bool = False) -> tuple[list[dict], bool]:
    if not path.exists():
        return [], False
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
                    return rows, True
                raise JournalCorruption(f"corrupt TWAP {path.stem} archive at line {number}") from e
            if not isinstance(row, dict):
                raise JournalCorruption(f"corrupt TWAP {path.stem} archive at line {number}: record is not an object")
            rows.append(row)
        offset += len(line)
    return rows, False


def load(state: Path = STATE, kind: str = "events") -> list[dict]:
    return _read_archive(Path(state) / f"{kind}.jsonl")[0]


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


def _record(state: Path = STATE, users=None, fetch: Callable = fetch_history, clock: Callable = utc) -> dict:
    """Append immutable native observations, with availability timed AFTER each response."""
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    started = utc(clock())
    _publish_registry(state, started)
    if users is None:
        d = declared_flow.load()
        users = d["user"].dropna().tolist() if len(d) else []
    users = sorted({str(u).lower() for u in users if re.fullmatch(r"0x[0-9a-fA-F]{40}", str(u))})
    old = load(state, "polls")
    if any(p["wallets"] and utc(p["started"]).floor("h") == started.floor("h") for p in old):
        return {"status": "already polled this hour", "polled": 0, "discovered": len(users), "new": 0, "failed": 0}
    last = {r["user"]: p["completed"] for p in old for r in p["wallets"] if r["ok"]}
    selected = sorted(users, key=lambda u: (last.get(u, ""), u))[:MAX_USERS]
    keys = {r["key"] for r in load(state)}
    added, results = [], []
    for user in selected:
        try:
            rows = fetch(user)
            seen = utc(clock())
            if not isinstance(rows, list):
                raise ValueError("twapHistory response is not a list")
            append(state, "raw", [{"user": user, "seen": str(seen), "response": rows}])
            parsed = [parse(r, user, seen) for r in rows]
            for r in parsed:
                if r is not None and r["key"] not in keys:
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
    completed = utc(clock())
    for observation in added:
        observation["available_at"] = str(completed)
    append(state, "events", added)
    failed = sum(not r["ok"] for r in results)
    poll = {"started": str(started), "completed": str(completed), "wallets": results,
            "discovered": len(users), "new": len(added), "failed": failed}
    append(state, "polls", [poll])
    return {"status": "partial" if failed else ("ok" if results else "no wallets"),
            "polled": len(results), "discovered": len(users), "new": len(added), "failed": failed}


def record(state: Path = STATE, users=None, fetch: Callable = fetch_history, clock: Callable = utc) -> dict:
    """Nonblocking OS lock: overlapping ticks cannot append duplicate observations."""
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
            return {"status": "poll already running", "polled": 0, "new": 0, "failed": 0}
        try:
            recovered = []
            for kind in ("raw", "events", "polls"):
                _, repaired = _read_archive(state / f"{kind}.jsonl", recover=True)
                if repaired:
                    recovered.append(kind)
            result = _record(state, users, fetch, clock)
            if recovered:
                result["recovered"] = recovered
            return result
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def available(state: Path, at: pd.Timestamp) -> bool:
    at = utc(at)
    polls = [p for p in load(state, "polls") if utc(p["completed"]) <= at]
    if not polls:
        return False
    p = polls[-1]
    try:
        _registry_start(state)
        load(state, "events")
        load(state, "raw")
    except (ValueError, KeyError, TypeError, OSError):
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
    for r in load(state):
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
    for kind in ("events", "raw"):
        load(state, kind)
    if (Path(state) / "registry.json").exists():
        _registry_start(state)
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
    except (ValueError, KeyError, TypeError, OSError):
        return ["TWAP lifecycle storage corrupt or unreadable; collection/signals blocked; inspect local archive and registry."]


def _status_line(state: Path = STATE) -> str:
    polls = load(state, "polls")
    if not polls:
        return "TWAP lifecycle: awaiting first native poll (paper only)."
    p = polls[-1]
    ok = sum(r["ok"] for r in p["wallets"])
    age = max(0., (utc() - utc(p["completed"])).total_seconds() / 3600)
    return (f"TWAP lifecycle: {len(load(state))} events archived; latest {p['completed']}, "
            f"{ok}/{p['discovered']} wallets read, failed {p['failed']}; age {age:.1f}h. "
            "Monitored cohort only; twap_abort needs 12 nonzero coins, no evidence yet.")


def status_line(state: Path = STATE) -> str:
    try:
        problems = health(state)
        if any("corrupt" in p for p in problems):
            return problems[0]
        return _status_line(state)
    except (ValueError, KeyError, TypeError, OSError):
        return "TWAP lifecycle storage corrupt or unreadable; source unavailable."


if __name__ == "__main__":
    print(json.dumps(record()))
    print(status_line())
