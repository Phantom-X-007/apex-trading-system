"""File helpers shared by the loops."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Union


def replace_retry(src: Union[str, Path], dst: Union[str, Path], tries: int = 40, wait_s: float = 0.05) -> None:
    """os.replace(src, dst), retried while Windows refuses it. On Windows a replace fails with PermissionError (WinError 5 or 32) while
    any other process has dst open, even for a moment: the Control Center reads the paper books' files every 20 s, and on 2026-11-18
    06:08 stack_combo's pass stopped part way on paper_venue.json. A reader holds a file for milliseconds, so a short wait clears it;
    the last failure is raised as before (about 5 s at the defaults)."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait_s * (1 + i // 10))
