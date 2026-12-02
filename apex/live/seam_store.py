"""Tamper-evident JSON store for the P13 netting and P16 slippage seams: advisory telemetry only, it never touches an order.

One JSON document {"version": 1, "base_prev": hash, "records": [...], "head": hash}. Each record's "sha256" is SHA-256 of the previous
hash joined to the record's canonical JSON (sorted keys, Decimal as its exact string, no float, no NaN), so an edited, dropped or
reordered record breaks the chain. Written whole by fsutil.write_durable (fsync'd temp file, replace, .bak). The chain is unkeyed: it
catches damage and naive edits, not a writer who recomputes every hash. A file that fails verification is never appended to."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import List, Mapping, Tuple, Union

from ..fsutil import write_durable

VERSION = 1
GENESIS = "0" * 64
KEEP = 2000


class SealBroken(ValueError):
    """The store on disk is unreadable, malformed or off-chain: nothing is appended to it."""


def plain(x):
    """x as JSON-safe plain data: Decimal -> exact str. Raises ValueError on a float, a non-finite Decimal or an unknown type."""
    if isinstance(x, Decimal):
        if not x.is_finite():
            raise ValueError("non-finite Decimal in sealed record")
        return str(x)
    if x is None or isinstance(x, (str, bool, int)):
        return x
    if isinstance(x, Mapping) and all(isinstance(k, str) for k in x):
        return {k: plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    raise ValueError(f"unsupported value in sealed record: {type(x).__name__}")


def _seal(body: Mapping, prev: str) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(prev.encode("ascii") + raw).hexdigest()


def _is_hash(h) -> bool:
    return isinstance(h, str) and len(h) == 64 and all(c in "0123456789abcdef" for c in h)


def _no_constant(name):
    raise ValueError(f"{name} in sealed store")


def _load(p: Path) -> Tuple[str, dict]:
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return "missing", {"base_prev": GENESIS, "records": []}
    except OSError as e:
        return f"unreadable:{type(e).__name__}", {}
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
        if not (isinstance(doc, dict) and doc.get("version") == VERSION and isinstance(doc.get("records"), list)
                and _is_hash(doc.get("base_prev"))):
            return "malformed", {}
        prev = doc["base_prev"]
        for rec in doc["records"]:
            if not (isinstance(rec, dict) and _is_hash(rec.get("sha256"))):
                return "malformed", {}
            if _seal({k: v for k, v in rec.items() if k != "sha256"}, prev) != rec["sha256"]:
                return "tampered", {}
            prev = rec["sha256"]
        return ("ok", doc) if doc.get("head") == prev else ("tampered", {})
    except (UnicodeDecodeError, ValueError, TypeError):
        return "malformed", {}


def verify_sealed(path: Union[str, Path]) -> Tuple[bool, str, List[dict]]:
    """(ok, reason, records). A missing file is ok and empty; unreadable, malformed or off-chain is not ok and returns no records."""
    reason, doc = _load(Path(path))
    return (reason in ("ok", "missing")), reason, list(doc.get("records", []))


def append_sealed(path: Union[str, Path], record: Mapping, *, keep: int = KEEP) -> dict:
    """Seals record onto the chain and writes the store durably; returns the record as written. Keeps the newest `keep` records
    (base_prev then carries the hash before the first kept one). Raises SealBroken on a bad store, ValueError on a bad record."""
    if type(keep) is not int or keep < 1:
        raise ValueError("keep must be a positive int")
    p = Path(path)
    reason, doc = _load(p)
    if reason not in ("ok", "missing"):
        raise SealBroken(f"{p}: {reason}; not appended")
    body = plain(dict(record))
    body.pop("sha256", None)
    recs = doc["records"]
    sealed = {**body, "sha256": _seal(body, recs[-1]["sha256"] if recs else doc["base_prev"])}
    recs = recs + [sealed]
    base = recs[-keep - 1]["sha256"] if len(recs) > keep else doc["base_prev"]
    recs = recs[-keep:]
    write_durable(p, {"version": VERSION, "base_prev": base, "records": recs, "head": recs[-1]["sha256"]})
    return sealed
