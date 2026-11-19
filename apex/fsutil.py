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


# ------------------------------------------------------------------------------------------------ lane F (fix/laneD): cache frames
# Kept as one block apart from the JSON helpers so a merge with fix/laneE1 (write_durable, read_json_safe) touches nothing here.
# Annotations are strings (from __future__), so Optional needs no import at runtime.
def _frame_tmp(path: Path) -> Path:
    import secrets
    return path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")


def _fsync_parent(d: Path) -> None:
    if os.name == "nt":                                        # Windows cannot open a directory to flush it; NTFS journals the rename
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_frame(path: Union[str, Path], write) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _frame_tmp(path)
    try:
        write(tmp)
        with open(tmp, "rb+") as f:                            # flushed to disk before it takes the old file's place
            os.fsync(f.fileno())
        replace_retry(tmp, path)
        _fsync_parent(path.parent)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def write_parquet(df, path: Union[str, Path]) -> None:
    """A frame written whole or not at all (lane F, F-3): to a temporary name of this write's own beside it, fsync'd, then replace_retry,
    so a reader in another process, or a power cut, never meets a half-written file."""
    _write_frame(path, lambda tmp: df.to_parquet(tmp))


def write_csv(df, path: Union[str, Path], **kw) -> None:
    """write_parquet for a CSV."""
    _write_frame(path, lambda tmp: df.to_csv(tmp, **kw))


def read_parquet_or_aside(path: Union[str, Path], notes: Optional[list] = None, retry_s: float = 0.2):
    """For a cache this process owns and rewrites: the frame, or None when there is none (fetch it whole). A file that does not parse
    (ValueError, which pyarrow's ArrowInvalid is) on a second read too is moved aside to <name>.bad-<time> and None returned, so the caller
    fetches again instead of failing every hour. An OSError (PermissionError while another process holds it, a disk fault) is raised: this
    pass skips the file and must not write it. If the move aside fails, the parse error is raised, so the file is never overwritten."""
    import pandas as pd
    path = Path(path)
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except OSError:
        raise
    except ValueError:
        time.sleep(retry_s)                                    # a writer from before F-3 may have been mid-write: read once more
    try:
        return pd.read_parquet(path)
    except OSError:
        raise
    except ValueError as e:
        aside = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%dT%H%M%S')}")
        os.replace(path, aside)                                # raises if it cannot be moved: nothing then overwrites it
        if notes is not None:
            notes.append(f"{path.name}: unreadable ({type(e).__name__}), moved aside to {aside.name} and fetched again")
        return None


def read_parquet_safe(path: Union[str, Path], notes: Optional[list] = None):
    """For readers that must not move anything (another process owns the file): the frame, or None with a note when it cannot be read."""
    import pandas as pd
    path = Path(path)
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except Exception as e:
        if notes is not None:
            notes.append(f"{path.name}: unreadable ({type(e).__name__}), left out this pass")
        return None
