"""Tamper-evident JSON store for the P13 netting and P16 slippage seams: advisory telemetry only, it never touches an order.

One JSON document, exactly {"version": 1, "base_prev": hash, "records": [one or more], "head": hash}. Each record's "sha256" is SHA-256
of the previous hash joined to the record's canonical JSON (sorted keys, Decimal as its exact string, no float, no NaN), so an edited,
dropped or reordered record breaks the chain. Read strictly: duplicate keys, floats, NaN, other top-level keys, a bool version, zero
records or nesting past the recursion limit are malformed. A path that is a symlink, or whose .bak, .lock or any ancestor is one
(dangling too), is refused. Appends hold <name>.lock (apex.compact's OS lock, released with the handle) around the read-modify-write
and go through fsutil.write_durable (fsync'd temp file, replace, .bak). The chain is unkeyed: it catches damage and naive edits, not
a writer who recomputes every hash. A store that fails verification is never appended to."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import List, Mapping, Tuple, Union

from ..compact import _try_lock, _unlock
from ..fsutil import BAK, write_durable

VERSION = 1
GENESIS = "0" * 64
KEEP = 2000
LOCK = ".lock"
LOCK_WAIT_S = 5.0
TOP_KEYS = frozenset({"version", "base_prev", "records", "head"})


class SealBroken(ValueError):
    """The store on disk is unreadable, malformed, symlinked or off-chain: nothing is appended to it."""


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


def _refuse(what):
    raise ValueError(f"{what} in sealed store")


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            _refuse("duplicate key")
        out[k] = v
    return out


def _symlinked(p: Path) -> bool:
    a = p.absolute()
    return any(x.is_symlink() for x in (a, a.with_name(a.name + BAK), a.with_name(a.name + LOCK), *a.parents))


def _load(p: Path) -> Tuple[str, dict]:
    if _symlinked(p):
        return "symlink", {}
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return "missing", {"base_prev": GENESIS, "records": []}
    except OSError as e:
        return f"unreadable:{type(e).__name__}", {}
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_float=lambda s: _refuse("float"),
                         parse_constant=_refuse)
        if not (isinstance(doc, dict) and set(doc) == TOP_KEYS and type(doc["version"]) is int and doc["version"] == VERSION
                and isinstance(doc["records"], list) and doc["records"] and _is_hash(doc["base_prev"]) and _is_hash(doc["head"])):
            return "malformed", {}
        prev = doc["base_prev"]
        for rec in doc["records"]:
            if not (isinstance(rec, dict) and _is_hash(rec.get("sha256"))):
                return "malformed", {}
            if _seal({k: v for k, v in rec.items() if k != "sha256"}, prev) != rec["sha256"]:
                return "tampered", {}
            prev = rec["sha256"]
        return ("ok", doc) if doc["head"] == prev else ("tampered", {})
    except (UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return "malformed", {}


def verify_sealed(path: Union[str, Path]) -> Tuple[bool, str, List[dict]]:
    """(ok, reason, records). A missing file is ok and empty; anything else not verified is not ok and returns no records."""
    reason, doc = _load(Path(path))
    return (reason in ("ok", "missing")), reason, list(doc.get("records", []))


@contextlib.contextmanager
def _locked(p: Path, wait_s: float):
    fd = os.open(p.with_name(p.name + LOCK), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        stop = time.monotonic() + wait_s
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() >= stop:
                    raise TimeoutError(f"{p}: another writer holds {p.name}{LOCK}") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                _unlock(fd)
    finally:
        os.close(fd)


def append_sealed(path: Union[str, Path], record: Mapping, *, keep: int = KEEP, lock_wait_s: float = LOCK_WAIT_S) -> dict:
    """Seals record onto the chain under the store's lock and writes it durably; returns the record as written. Keeps the newest
    `keep` (base_prev then carries the hash before the first kept one). Raises SealBroken on a bad or symlinked store, ValueError
    on a bad record (not a mapping, a reserved "sha256" key, a float), TimeoutError when the lock stays held."""
    if not isinstance(record, Mapping) or "sha256" in record:
        raise ValueError("record must be a mapping without the reserved 'sha256' key")
    if type(keep) is not int or keep < 1:
        raise ValueError("keep must be a positive int")
    body = plain(dict(record))
    p = Path(path)
    if _symlinked(p):
        raise SealBroken(f"{p}: symlink; not appended")
    p.parent.mkdir(parents=True, exist_ok=True)
    with _locked(p, lock_wait_s):
        reason, doc = _load(p)
        if reason not in ("ok", "missing"):
            raise SealBroken(f"{p}: {reason}; not appended")
        recs = doc["records"]
        sealed = {**body, "sha256": _seal(body, recs[-1]["sha256"] if recs else doc["base_prev"])}
        recs = recs + [sealed]
        base = recs[-keep - 1]["sha256"] if len(recs) > keep else doc["base_prev"]
        recs = recs[-keep:]
        write_durable(p, {"version": VERSION, "base_prev": base, "records": recs, "head": recs[-1]["sha256"]})
    return sealed
