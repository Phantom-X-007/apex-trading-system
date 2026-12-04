"""Holdouts are opened once (GROUND_TRUTH section 5): the one guard every study's opening goes through (audit S06).

open_once(name, path, source) is called before the holdout is read:
- the first opening of `name` writes `name` as a line of `path` (the format every reader of these files splits on) and a full record in
  `holdout_openings.jsonl` beside it: the UTC time, the git commit and a hash of the calling module's source;
- a second opening raises SystemExit and records nothing, so nothing is read and no new number can appear under the old registration;
- the one exception is a deliberate re-read the owner approves: `<name>_REOPEN_APPROVED` beside `path` holding this source's hash (for a bug
  in the scorer, never for a new rule). It stays valid for that exact code until the owner removes it; any code change needs a new hash.
  Each re-read is recorded with both hashes, so a re-run on changed code stays visible.
Research only: no order, no live file.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd

RECORDS = "holdout_openings.jsonl"


def code_hash(source: str) -> str:
    """sha256 of the module's source, line endings normalised, so a checkout's CRLF or LF does not change it."""
    raw = Path(source).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _commit(source: str) -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(source).resolve().parent, capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or "unknown"
    except Exception:                                        # no git on this machine: the code hash still identifies the code
        return "unknown"


def opened_before(name: str, path: Path) -> bool:
    path = Path(path)
    return path.exists() and name in path.read_text(encoding="utf-8").split()


def _last_hash(name: str, records: Path) -> Optional[str]:
    if not records.exists():
        return None
    last = None
    for line in records.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("name") == name:
            last = r.get("code_hash")
    return last


def open_once(name: str, path: Path, source: str, what: str = "holdout", now: Optional[pd.Timestamp] = None,
              windows: Sequence[str] = ()) -> bool:
    """Records the opening of `name` before its holdout is read, or refuses a second one (SystemExit). True for an approved re-read.
    `windows` names the apex.holdout_guard.SEALED_WINDOWS this opening covers (W62 F6); the guard admits rows of a window only for a
    record that names it. Omitted, the record is written exactly as before."""
    path = Path(path)
    h = code_hash(source)
    records = path.parent / RECORDS
    approval = path.parent / f"{name}_REOPEN_APPROVED"
    reopen = opened_before(name, path)
    if reopen and not (approval.exists() and h in approval.read_text(encoding="utf-8").split()):
        raise SystemExit(f"REFUSED: {name}'s {what} was opened before ({path}); a second opening under the same registration is not new "
                         f"evidence and is not read. For a bug in the scorer only, the owner can approve re-reads of this exact code by writing its hash "
                         f"into {approval}: {h}")
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {"name": name, "what": what, "opened": t, "commit": _commit(source), "module": Path(source).name, "code_hash": h, "file": str(path)}
    if windows:
        rec["windows"] = sorted({str(w) for w in windows})
    if reopen:
        rec.update(reopen_approved=str(approval), previous_code_hash=_last_hash(name, records) or "unknown (opened before records were kept)")
        print(f"note: {name}'s {what} is re-read under the owner's approval ({approval}); recorded with both code hashes", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(name + "\n")
    with open(records, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return reopen
