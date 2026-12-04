"""Who wrote a journal row: the writer side of the W62 A-9 host-stamp contract (docs/pending/W62_HOST_TAG_JOURNAL_FOLLOWUP.md).

The ownership readers in apex/live/w60_wiring_providers.py (host_owned_ids, via jsonl_ids / record_ids / router_journal_ids) treat a
journal row as this machine's only when it names this machine under HOST_FIELD, and read BOOT_FIELD to catch one boot recorded under
two names. stamp() is what a writer adds to every row it makes:

  HOST_FIELD: exch_stops.host_id() at write time (APEX_HOST_ID, else the hostname): the very name the readers compare against;
  BOOT_FIELD: this OS boot (Linux /proc/sys/kernel/random/boot_id; elsewhere the boot time from psutil.boot_time()), when readable.

A name machines may share (SHARED_HOST_IDS, or no name at all) is refused exactly as the readers refuse it: the reader counts this
machine's own shared-name stamp as no stamp, so the writer writes none (and no boot id, which the reader ignores without a host).
Such rows stay unstamped, which the readers do not own by default: nothing is claimed for cancel on a machine with no name of its own.
stamp() never raises: a row that cannot be stamped is written unstamped (not owned), never refused, so a reduction is never blocked.

Writers: apex/carry_exec/executor.py (Journal.append), apex/live/hl_universal_router.py (HashChainJournal.append) and the rail kernel
of apex/live/mt5_gold_fx_exec.py, prediction_markets_exec.py and deribit_options_exec.py (_RailBase._try_append). New rows carry the
stamp inside the hashed record; old rows are read and verified unchanged.
"""
from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from . import exch_stops as xs

HOST_FIELD, BOOT_FIELD = "host", "boot_id"   # == w60_wiring_providers.HOST_FIELD / BOOT_FIELD (test-pinned)
SHARED_HOST_IDS = ("apex-server",)           # == mainnet.SHARED_HOST_IDS == w60_wiring_providers.SHARED_HOST_IDS (test-pinned)
LINUX_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def host() -> Optional[str]:
    """This machine's own name as the readers compare it (str(exch_stops.host_id()).strip()), or None when it is empty or shared."""
    try:
        h = str(xs.host_id()).strip()
    except Exception:
        return None
    return None if not h or h.lower() in SHARED_HOST_IDS else h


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


def stamp() -> Dict[str, str]:
    """{HOST_FIELD: host(), BOOT_FIELD: boot_id()} for a row this machine writes now; {} when this machine has no name of its own."""
    h = host()
    if h is None:
        return {}
    out = {HOST_FIELD: h}
    b = boot_id()
    if b:
        out[BOOT_FIELD] = b
    return out


def stamped(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A copy of `row` with this machine's stamp (the stamp wins over any field of the same name); `row` itself is not changed."""
    return {**row, **stamp()}
