"""Who wrote a journal row: the writer side of the W62 A-9 host-stamp contract (docs/pending/W62_HOST_TAG_JOURNAL_FOLLOWUP.md).

The ownership readers in apex/live/w60_wiring_providers.py (host_owned_ids, via jsonl_ids / record_ids / router_journal_ids) treat a
journal row as this machine's only when it names this machine under HOST_FIELD, and read BOOT_FIELD to catch one boot recorded under
two names. stamp() is what a writer adds to every row it makes:

  HOST_FIELD: host_id() at write time (APEX_HOST_ID, else the hostname): the very name exch_stops.host_id / mainnet.host_id give and
              the readers compare against (test-pinned equal);
  BOOT_FIELD: this OS boot (Linux /proc/sys/kernel/random/boot_id; elsewhere the boot time from psutil.boot_time()), when readable.

A name machines may share (SHARED_HOST_IDS, or no name at all) is refused exactly as the readers refuse it: the reader counts this
machine's own shared-name stamp as no stamp, so the writer writes none (and no boot id, which the reader ignores without a host).
Such rows stay unstamped, which the readers do not own by default: nothing is claimed for cancel on a machine with no name of its own.

A stamp that cannot be made is never quiet (W63 review): stamp() still never raises (a row that cannot be stamped is written
unstamped, never refused, so a reduction is never blocked), but it records a loud, structured alert first (record_fault: an ERROR log
line "ALERT HOST_STAMP_FAILED {json}" on this module's logger, and the alert in FAULTS). A writer that must not write an unstamped
row (an opening's plan row) calls stamp_checked(), which raises HostStampError instead.

Leaf module: it imports no other apex module, so every journal writer can import it without an import cycle.

Writers: apex/carry_exec/executor.py (Journal.append), apex/live/hl_universal_router.py (HashChainJournal.append), the rail kernel
of apex/live/mt5_gold_fx_exec.py, prediction_markets_exec.py and deribit_options_exec.py (_RailBase._try_append) and the Stage 5 / 6
executors of apex/live/stage5_7_live_executors.py (_journal). New rows carry the stamp inside the hashed record; old rows are read and
verified unchanged.
"""
from __future__ import annotations

import collections
import functools
import json
import logging
import os
import socket
import threading
from pathlib import Path
from typing import Any, Deque, Dict, Mapping, Optional, Tuple

HOST_FIELD, BOOT_FIELD = "host", "boot_id"   # == w60_wiring_providers.HOST_FIELD / BOOT_FIELD (test-pinned)
FAULT_FIELD = "host_stamp_fault"             # a row written unstamped on a reduction path names its fault here (readers ignore it)
SHARED_HOST_IDS = ("apex-server",)           # == mainnet.SHARED_HOST_IDS == w60_wiring_providers.SHARED_HOST_IDS (test-pinned)
LINUX_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")

ALERT = "HOST_STAMP_FAILED"
HOST_ID_UNREADABLE, HOST_ID_EMPTY, HOST_ID_SHARED = "HOST_ID_UNREADABLE", "HOST_ID_EMPTY", "HOST_ID_SHARED"
LOG = logging.getLogger(__name__)
FAULTS: Deque[Dict[str, str]] = collections.deque(maxlen=256)   # the most recent alerts, newest last (for status pages and tests)
_FAULTS_LOCK = threading.Lock()


class HostStampError(RuntimeError):
    """This machine cannot stamp a row: code is HOST_ID_UNREADABLE, HOST_ID_EMPTY or HOST_ID_SHARED."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def host_id(env: Mapping[str, str] = os.environ) -> str:
    """This machine's name: APEX_HOST_ID where it is set, otherwise the hostname. The rule of exch_stops.host_id (test-pinned equal),
    kept here so this module imports no other apex module."""
    return str(env.get("APEX_HOST_ID") or "").strip() or socket.gethostname()


def _resolve() -> Tuple[Optional[str], str, str]:
    """(this machine's own name, "", "") or (None, fault code, detail)."""
    try:
        h = str(host_id()).strip()
    except Exception as e:                             # an unreadable hostname is a fault, never a crash of the writer
        return None, HOST_ID_UNREADABLE, type(e).__name__
    if not h:
        return None, HOST_ID_EMPTY, ""
    if h.lower() in SHARED_HOST_IDS:
        return None, HOST_ID_SHARED, h
    return h, "", ""


def host() -> Optional[str]:
    """This machine's own name as the readers compare it (str(host_id()).strip()), or None when it is empty, shared or unreadable."""
    return _resolve()[0]


@functools.lru_cache(maxsize=1)
def boot_id() -> Optional[str]:
    """An id of the current OS boot, read once per process, or None when it cannot be read."""
    try:
        b = LINUX_BOOT_ID.read_text(encoding="ascii").strip()
        if b:
            return b
    except (OSError, ValueError):
        pass
    try:
        import psutil                                  # optional (pyproject "ops" extra)
        t = int(psutil.boot_time())
        return f"boot_time:{t}" if t > 0 else None
    except Exception:
        return None


def record_fault(code: str, *, writer: str = "", event: str = "", detail: str = "", alert: str = ALERT) -> Dict[str, str]:
    """The loud, structured alert of a row written without its stamp (or not written): an ERROR log line "ALERT <alert> <json>" on
    this module's logger and the same dict appended to FAULTS. Never raises: it runs on reduction paths."""
    rec = {"alert": str(alert), "code": str(code), "writer": str(writer), "event": str(event), "detail": str(detail)[:200]}
    try:
        with _FAULTS_LOCK:
            FAULTS.append(rec)
        LOG.error("ALERT %s %s", rec["alert"], json.dumps(rec, sort_keys=True))
    except Exception:                                  # a broken log handler must not block a reduction
        pass
    return rec


def stamp_checked() -> Dict[str, str]:
    """{HOST_FIELD: host(), BOOT_FIELD: boot_id()} for a row this machine writes now; raises HostStampError (no alert recorded: the
    caller decides) when this machine has no name of its own or it cannot be read."""
    h, code, detail = _resolve()
    if h is None:
        raise HostStampError(code, detail)
    out = {HOST_FIELD: h}
    b = boot_id()
    if b:
        out[BOOT_FIELD] = b
    return out


def stamp(*, writer: str = "", event: str = "") -> Dict[str, str]:
    """stamp_checked(), or {} after record_fault when this machine cannot stamp: never raises, never quiet."""
    try:
        return stamp_checked()
    except Exception as e:
        record_fault(getattr(e, "code", HOST_ID_UNREADABLE), writer=writer, event=event, detail=getattr(e, "detail", type(e).__name__))
        return {}


def stamped(row: Mapping[str, Any], *, writer: str = "", event: str = "") -> Dict[str, Any]:
    """A copy of `row` with this machine's stamp (the stamp wins over any field of the same name); `row` itself is not changed."""
    return {**row, **stamp(writer=writer, event=event)}
