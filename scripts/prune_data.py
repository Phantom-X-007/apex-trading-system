"""Free disk by deleting the raw originals that compaction kept, once they are old and their compacted copy is in place. Dry run by default.

    python scripts/prune_data.py                       what would go, and how much, for originals of days older than 30 days
    python scripts/prune_data.py --days 45 --apply     delete them

Why: recorded data grows about 1 GB a day on the PC (docs/HL_EDGE.md). apex.compact rewrites closed days smaller but never deletes:
every original goes to data/hl/_before_compact (docs/TAPE_COMPACTION.md: "Backup deletion is the owner's decision"). This is that
decision as a rule. Only these, and only when the compacted file it was replaced by exists and is not empty:

    _before_compact/outcomes_trades/<day>.jsonl           -> data/hl/outcomes/trades/<day>.jsonl.xz
    _before_compact/tape/parquet/<kind>/<day>/<HH>.csv.gz -> data/hl/tape/<kind>/<day>/<HH>.parquet
    _before_compact/tape/<kind>/<day>/<HH>.csv.gz         -> data/hl/tape/<kind>/<day>/<HH>.csv.gz   (gzip recompressed in place)

Nothing in data/hl/tape or data/hl/outcomes itself is touched, nor anything else under _before_compact. The day is read from the path,
so a file's age is its recorded day, not when it was copied. Public market data only; no state, no keys. Run on the server weekly
(deploy/README.md, "Disk") and on the PC when the owner chooses (docs/RUNBOOK.md).
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "hl"
MIN_DAYS = 7                 # never younger: compaction itself waits two closed days, and a week leaves time to notice a bad one
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _day(name: str) -> Optional[datetime]:
    if not DAY.match(name):
        return None
    try:
        return datetime.strptime(name, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def counterpart(original: Path, data: Path = DATA) -> tuple[Optional[Path], Optional[datetime]]:
    """(the compacted file this original was replaced by, the original's recorded day); (None, None) for anything not of a known layout."""
    backup = data / "_before_compact"
    try:
        rel = original.relative_to(backup).parts
    except ValueError:
        return None, None
    if len(rel) == 2 and rel[0] == "outcomes_trades" and rel[1].endswith(".jsonl"):
        day = rel[1][: -len(".jsonl")]
        return data / "outcomes" / "trades" / f"{day}.jsonl.xz", _day(day)
    if rel and rel[0] == "tape" and rel[-1].endswith(".csv.gz"):
        hour = rel[-1][: -len(".csv.gz")]
        if not (len(hour) == 2 and hour.isdecimal()):
            return None, None
        if len(rel) == 5 and rel[1] == "parquet":
            _, _, kind, day, _ = rel
            return data / "tape" / kind / day / f"{hour}.parquet", _day(day)
        if len(rel) == 4 and rel[1] != "parquet":
            _, kind, day, name = rel
            return data / "tape" / kind / day / name, _day(day)
    return None, None


def plan(days: int, now: Optional[datetime] = None, data: Path = DATA) -> dict:
    if days < MIN_DAYS:
        raise ValueError(f"--days must be at least {MIN_DAYS}")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = {"cutoff_day": cutoff.strftime("%Y-%m-%d"), "delete": [], "bytes": 0, "kept_no_copy": [], "unknown": 0, "too_recent": 0}
    backup = data / "_before_compact"
    if not backup.is_dir():
        return out
    for p in sorted(backup.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        target, day = counterpart(p, data)
        if target is None or day is None:
            out["unknown"] += 1
            continue
        if day >= cutoff:
            out["too_recent"] += 1
            continue
        if not target.is_file() or target.stat().st_size == 0:
            out["kept_no_copy"].append(str(p.relative_to(data)))
            continue
        out["delete"].append(p)
        out["bytes"] += p.stat().st_size
    return out


def apply(found: dict, data: Path = DATA) -> int:
    n = 0
    for p in found["delete"]:
        try:
            p.unlink()
            n += 1
        except OSError as e:
            print(f"not deleted: {p} ({type(e).__name__})")
    backup = data / "_before_compact"
    for d in sorted((x for x in backup.rglob("*") if x.is_dir()), reverse=True):   # folders the deletions emptied
        try:
            d.rmdir()
        except OSError:
            pass
    return n


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--days", type=int, default=30, help=f"keep originals of the last N recorded days (at least {MIN_DAYS}; default 30)")
    a.add_argument("--apply", action="store_true", help="delete; without it, only report")
    a.add_argument("--data", type=Path, default=DATA, help=argparse.SUPPRESS)
    x = a.parse_args(argv)
    found = plan(x.days, data=x.data)
    summary = {"cutoff_day": found["cutoff_day"], "originals": len(found["delete"]), "gb": round(found["bytes"] / 1e9, 2),
               "kept_without_compacted_copy": len(found["kept_no_copy"]), "too_recent": found["too_recent"], "other_files_left_alone": found["unknown"]}
    if x.apply:
        summary["deleted"] = apply(found, x.data)
    print(json.dumps(summary))
    for p in found["kept_no_copy"][:20]:
        print("  kept, its compacted copy is missing:", p)
    if not x.apply:
        print("Dry run. Pass --apply to delete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
