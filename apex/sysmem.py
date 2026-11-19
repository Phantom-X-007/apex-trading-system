"""Memory still available to programs, on Windows and on Linux. For apex/hl_status.py's memory check and MemoryWatch.

apex.hl_status.commit_free_gb answers only on Windows (GlobalMemoryStatusEx) and returns None elsewhere, so on the Tokyo server the
memory line and the "memory is nearly gone" alert never appear. This module gives the same quantity there:

    Windows   the page-file-backed commit still free (ullAvailPageFile), exactly what hl_status reads today
    Linux     MemAvailable + SwapFree from /proc/meminfo; inside a container with a cgroup v2 memory limit, also capped by
              memory.max - memory.current, since /proc/meminfo shows the whole host there

NOTE for apex/hl_status.py's owner (not edited here, 2026-11-18, lane E2): replace the body of commit_free_gb with
`from .sysmem import commit_free_gb as _c; return _c()` (or import it in its place). Same unit (GB of 1e9 bytes), same None when unknown.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

MEMINFO = Path("/proc/meminfo")
CGROUP = Path("/sys/fs/cgroup")


def _meminfo_kb(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[name.strip()] = int(parts[0])            # kB, as the kernel writes it
    return out


def linux_free_gb(meminfo: Path = MEMINFO, cgroup: Path = CGROUP) -> Optional[float]:
    try:
        kb = _meminfo_kb(meminfo.read_text(encoding="ascii", errors="replace"))
    except OSError:
        return None
    if "MemAvailable" not in kb:
        return None
    free = (kb["MemAvailable"] + kb.get("SwapFree", 0)) * 1024
    try:
        limit = (cgroup / "memory.max").read_text().strip()
        if limit.isdigit():
            used = int((cgroup / "memory.current").read_text().strip())
            free = min(free, max(int(limit) - used, 0))
    except (OSError, ValueError):
        pass
    return free / 1e9


def windows_free_gb() -> Optional[float]:
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in ("phys", "phys_free", "page", "page_free", "virt", "virt_free", "ext")]

    st = Status()
    st.length = ctypes.sizeof(Status)
    return st.page_free / 1e9 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else None


def commit_free_gb() -> Optional[float]:
    """Memory plus page file (swap) still available to programs, in GB. None where it cannot be read."""
    try:
        if sys.platform == "win32":
            return windows_free_gb()
        if sys.platform.startswith("linux"):
            return linux_free_gb()
    except Exception:                                      # a status line must never take the page down
        return None
    return None
