"""Append-only decision trace. Each record carries the hash of the previous one, so edits and gaps are detectable."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple

GENESIS = "0" * 64


def _digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class DecisionTrace:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _last_hash(self) -> str:
        last = GENESIS
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def log(self, event: str, **fields) -> dict:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **fields,
               "prev": self._last_hash()}
        rec = json.loads(json.dumps(rec, default=str))           # what is hashed is exactly what is stored
        rec["hash"] = _digest(rec)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def rows(self) -> List[dict]:
        if not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def verify(self) -> Tuple[bool, str]:
        prev = GENESIS
        for i, r in enumerate(self.rows()):
            if r.get("prev") != prev:
                return False, f"record {i}: chain broken"
            if _digest(r) != r.get("hash"):
                return False, f"record {i}: contents changed"
            prev = r["hash"]
        return True, "ok"
