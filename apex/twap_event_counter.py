"""Count recorded TWAP events toward the TWAP-follow study's 60-event floor. Count only: no price, no return, no verdict. Read-only.

Why. `docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md` 1.6 says "no result is read before at least 60 distinct TWAP events have
accrued", and the W61 research audit (item A3a) found no count reported anywhere, so the read could never be scheduled. This module reads
the `twap_lifecycle` recorder's archive (`state/twap_lifecycle/events/*.jsonl.gz`, `registry.json`, the last line of `polls.jsonl`) and
returns how far the count has come. The Stage 1 desk dry-run (or anything else) can call `twap_event_progress()`; the CLI prints the same.

    python -m apex.twap_event_counter [--state state/twap_lifecycle] [--floor 60] [--json]

What counts (fixed here, before any return is looked at; nothing here reads a return):
  distinct_twaps      distinct (wallet, twap id) with any recorded event at or after the recorder's start (`registry.json`): history the
                      recorder found on its first poll is excluded, as the recorder's own signal excludes it.
  live_seen_twaps     PRIMARY. Of those, TWAPs whose first recorded `activated` event was observed (its `available_at`, else `seen`) while
                      no terminal or `finished` event for the same TWAP had yet been observed: a TWAP the follow rule could have seen while
                      it was still running. This is the count the 60-event floor is held against.
  terminal_twaps      TWAPs with a recorded terminal event (`terminated`, `stopped`, `error`) since the start: the `twap_abort` signal's rows.
Each is split into core perps and builder-dex markets (a coin with ':'). The follow rule's own gates (ADV share, depth, O2/O4/H1 vetoes)
need market data this counter does not read, so the gated count is lower and is not claimed here.

Clock: the recorder's own stamps (naive UTC). Nothing is written. A corrupt segment raises (as the recorder's reader does): a count that
skipped data would overstate nothing but would hide a broken tape.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

import pandas as pd

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
SCHEMA = "apex.twap_event_counter.v1"
STATE = Path("state/twap_lifecycle")
FLOOR = 60
SPEC = "docs/pending/TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md section 1.6"
TERMINAL = frozenset({"terminated", "stopped", "error"})
ENDED = TERMINAL | {"finished"}


class TapeError(ValueError):
    """A segment or registry the counter cannot read: the count is refused rather than understated."""


def _ts(value: Any) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if pd.isna(t):
        raise TapeError(f"unreadable stamp {value!r}")
    return t.tz_convert(None) if t.tzinfo is not None else t


def read_segment(path: Path) -> List[dict]:
    try:
        text = gzip.decompress(Path(path).read_bytes()).decode("utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (OSError, EOFError, zlib.error, ValueError, UnicodeError) as e:
        raise TapeError(f"corrupt TWAP segment {Path(path).name}") from e
    if not all(isinstance(r, dict) for r in rows):
        raise TapeError(f"corrupt TWAP segment {Path(path).name}: record is not an object")
    return rows


def iter_events(state: Path) -> Iterable[dict]:
    d = Path(state) / "events"
    for p in sorted(d.glob("*.jsonl.gz")) if d.is_dir() else []:
        yield from read_segment(p)


def recorder_start(state: Path) -> pd.Timestamp:
    try:
        return _ts(json.loads((Path(state) / "registry.json").read_text(encoding="utf-8"))["started"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise TapeError("missing or corrupt twap_lifecycle registry.json") from e


def last_poll(state: Path, max_bytes: int = 1 << 20) -> Optional[Dict[str, Any]]:
    """The last line of polls.jsonl (read from the end, so the file's size does not matter): when it completed and how many wallets answered."""
    p = Path(state) / "polls.jsonl"
    try:
        size = p.stat().st_size
        with open(p, "rb") as f:
            f.seek(max(0, size - max_bytes))
            tail = f.read().decode("utf-8", errors="replace").strip().splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        w = rec.get("wallets") or []
        return {"completed": rec.get("completed"), "wallets": len(w), "wallets_ok": sum(1 for x in w if isinstance(x, dict) and x.get("ok"))}
    return None


def count_events(rows: Iterable[Mapping[str, Any]], started: pd.Timestamp) -> Dict[str, Any]:
    """Pure: the three counts (module docstring) from event rows and the recorder start."""
    first_active: Dict[tuple, pd.Timestamp] = {}
    first_ended: Dict[tuple, pd.Timestamp] = {}
    seen_any: Dict[tuple, str] = {}
    terminal: Dict[tuple, str] = {}
    n_rows = 0
    for r in rows:
        ev = _ts(r["event"])
        if ev < started:
            continue
        n_rows += 1
        key = (str(r["user"]), str(r["twap_id"]))
        coin = str(r.get("coin", ""))
        seen_any.setdefault(key, coin)
        obs = _ts(r.get("available_at") or r["seen"])
        status = r.get("status")
        if status == "activated":
            if key not in first_active or obs < first_active[key]:
                first_active[key] = obs
        if status in ENDED:
            if key not in first_ended or obs < first_ended[key]:
                first_ended[key] = obs
        if status in TERMINAL:
            terminal.setdefault(key, coin)
    live = {k for k, t in first_active.items() if not (k in first_ended and first_ended[k] <= t)}

    def split(keys: Iterable[tuple], coins: Mapping[tuple, str]) -> Dict[str, int]:
        ks = list(keys)
        builder = sum(1 for k in ks if ":" in coins.get(k, ""))
        return {"total": len(ks), "core": len(ks) - builder, "builder_dex": builder}
    return {"rows_since_start": n_rows, "distinct_twaps": split(seen_any, seen_any), "live_seen_twaps": split(live, seen_any),
            "terminal_twaps": split(terminal, terminal),
            "first_live_observation": str(min((_ts(v) for v in first_active.values()), default=None)) if first_active else None}


def twap_event_progress(state: Path = STATE, floor: int = FLOOR) -> Dict[str, Any]:
    """Progress toward the floor, for a dashboard or the desk dry-run. Never a verdict; `reached` only says the read may now be scheduled."""
    state = Path(state)
    if not (state / "registry.json").exists():
        return {"schema": SCHEMA, "spec": SPEC, "status": "NO_RECORDER", "floor": floor, "count": 0, "reached": False,
                "detail": f"no registry.json under {state}"}
    started = recorder_start(state)
    c = count_events(iter_events(state), started)
    n = c["live_seen_twaps"]["total"]
    return {"schema": SCHEMA, "spec": SPEC, "status": "COUNTED", "recorder_start": str(started), "floor": floor, "count": n,
            "count_basis": "live_seen_twaps", "progress": round(min(1.0, n / floor), 4) if floor > 0 else 1.0, "reached": n >= floor,
            "counts": c, "last_poll": last_poll(state), "verdict": None,
            "note": "count only: no price or return was read; the follow rule's own gates (ADV share, depth, O2/O4/H1) are not applied, so the "
                    "gated event count is lower; the registered read is development on the first two thirds by receipt time, holdout once"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="apex.twap_event_counter")
    ap.add_argument("--state", default=os.environ.get("APEX_TWAP_STATE", str(STATE)))
    ap.add_argument("--floor", type=int, default=FLOOR)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = twap_event_progress(Path(a.state), a.floor)
    if a.json:
        print(json.dumps(res, indent=1))
    elif res["status"] != "COUNTED":
        print(f"TWAP events: {res['status']} ({res['detail']})")
    else:
        c = res["counts"]
        print(f"TWAP events toward the {res['floor']}-event floor: {res['count']} live-seen ({'reached' if res['reached'] else 'not reached'}); "
              f"distinct {c['distinct_twaps']['total']}, terminal {c['terminal_twaps']['total']}, since {res['recorder_start']}; "
              f"last poll {res['last_poll']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
