"""File helpers shared by the loops."""
from __future__ import annotations

import copy
import json
import os
import secrets
import time
from pathlib import Path
from typing import Callable, Optional, Union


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


# ------------------------------------------------------------------------------------------------ durable writes and safe reads
# A state file was written as tmp + os.replace with no flush to disk. After a power cut NTFS can keep the rename and lose the data, so
# the file reads as zeros or half a document (lane E audit, 2026-11-18: risk.json of 120 NUL bytes failed every hourly pass of the
# runner that owned it, and the mainnet loop read the same file as "not tripped"). write_durable forces the bytes to disk before the
# rename and keeps the last good version beside the file as <name>.bak, which read_json_safe falls back to.
BAK = ".bak"
CORRUPT_MARK = ".corrupt"


class CorruptFile(ValueError):
    """A state file and its .bak could not be read. A ValueError, as json's own error is, so existing handlers still catch it."""


def _encode(data, indent: Optional[int], default) -> bytes:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    return json.dumps(data, indent=indent, default=default).encode("utf-8")


def _good(raw: bytes, as_json: bool) -> bool:
    if not raw or not raw.strip(b"\x00 \r\n\t"):
        return False
    if not as_json:
        return True
    try:
        json.loads(raw.decode("utf-8"))
        return True
    except ValueError:
        return False


def _fsync_dir(d: Path) -> None:
    if os.name == "nt":                              # Windows cannot open a directory to flush it; NTFS journals the rename itself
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


def _write_replace(path: Path, raw: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        replace_retry(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


# Sensitive/ephemeral unlinked markers: never write a .bak copy so arming/key flags cannot leak into recovery bundles or resurrect on unlink.
_NO_BAK_NAMES = frozenset({"ARMED", "ARMED.host", "server_key.json", "HALT", "FLATTEN", "RESUME", "RESTART"})


def _is_sticky_risk_trip(p: Path, raw: bytes) -> bool:
    """OMS L7 (BAK_TRIP_STICKY): a tripped risk.json persists to .bak first so a locked replace never drops a live risk trip."""
    if p.name != "risk.json":
        return False
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError:
        return False
    return isinstance(obj, dict) and bool(obj.get("tripped"))


def write_durable(path: Union[str, Path], data, indent: Optional[int] = 1, default=None, backup: bool = True) -> None:
    """Writes data (bytes, str, or anything json.dumps takes) to path so that a power cut leaves either the old file or the new one:
    a temporary name of this write's own, flushed and fsync'd, then replace_retry. Path is replaced FIRST and only once that succeeds is
    path + '.bak' refreshed atomically (best-effort so a .bak lock never raises after p is committed, and a failed p replace never
    overwrites or loses the prior known-good .bak). Exception: a tripped risk.json persists to .bak first (OMS L7 BAK_TRIP_STICKY),
    still committing p even if .bak is locked before propagating any .bak error. Sensitive/ephemeral markers (_NO_BAK_NAMES) never
    write a .bak copy. Raises OSError as open() does."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = _encode(data, indent, default)
    as_json = not isinstance(data, (bytes, bytearray, memoryview, str)) or p.suffix == ".json"
    want_bak = backup and p.name not in _NO_BAK_NAMES and _good(raw, as_json)
    if want_bak and _is_sticky_risk_trip(p, raw):
        bak_err: Optional[OSError] = None
        try:
            _write_replace(p.with_name(p.name + BAK), raw)
            _fsync_dir(p.parent)
        except OSError as exc:
            bak_err = exc
        _write_replace(p, raw)
        _fsync_dir(p.parent)
        if bak_err is not None:
            raise bak_err
        return
    _write_replace(p, raw)
    _fsync_dir(p.parent)
    if want_bak:
        try:
            _write_replace(p.with_name(p.name + BAK), raw)
            _fsync_dir(p.parent)
        except OSError:
            pass


def _tell_corrupt(p: Path, used_bak: bool, notify: Optional[Callable[[str], object]]) -> None:
    """Once for each bad version of a file (its size and time): the owner hears that it was unreadable and what was read instead.
    The marker beside it is removed when the file next reads well. Never raises."""
    try:
        st = p.stat()
        sig = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        sig = "missing"
    mark = p.with_name(p.name + CORRUPT_MARK)
    try:
        if mark.read_text(encoding="utf-8").strip() == sig:
            return
    except OSError:
        pass
    msg = (f"APEX: {p} could not be read (damaged, perhaps by a power cut). "
           + ("The previous good copy (.bak) was read instead; the next write repairs it." if used_bak
              else "There was no good previous copy: it reads as empty or the step that needs it stops. Check the Control Center."))
    try:
        if notify is None:
            from .hl_status import popup as notify
        notify(msg)
    except Exception:                                # the reader must go on; the marker is left unwritten so a later read tells again
        return
    try:
        mark.write_text(sig, encoding="utf-8")
    except OSError:
        pass


def _read_bytes_retry(p: Path, tries: int = 4, wait_s: float = 0.05) -> bytes:
    """Read raw bytes, retrying brief Windows PermissionError sharing violations."""
    attempts = max(tries, 1)
    for i in range(attempts):
        try:
            return p.read_bytes()
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(wait_s)
    raise AssertionError("unreachable")


def read_json_safe(path: Union[str, Path], default=None, strict: bool = False, notify: Optional[Callable[[str], object]] = None,
                   status: Optional[dict] = None, recover_missing: bool = False):
    """The JSON in path; a copy of default when there is no file (unless recover_missing=True and path + '.bak' exists). Retries brief
    PermissionError on Windows. A file that cannot be read as JSON (zeros after a power cut, half a document, bad bytes) falls back to
    path + '.bak' and tells the owner once. With neither readable: strict raises CorruptFile (for a caller that must not run on a guess),
    otherwise default. OSError other than a missing file is raised as before (including OSError on .bak when recover_missing=True and
    path is missing). status, when given, gets "source": "main", "bak", "default" (no file) or "unreadable" (neither file read)."""
    p = Path(path)
    st = status if status is not None else {}
    missing = False
    try:
        raw = _read_bytes_retry(p)
    except FileNotFoundError:
        if not recover_missing:
            st["source"] = "default"
            return copy.deepcopy(default)
        missing = True
    if not missing:
        try:
            out = json.loads(raw.decode("utf-8"))
            st["source"] = "main"
            mark = p.with_name(p.name + CORRUPT_MARK)
            if mark.exists():
                try:
                    mark.unlink()
                except OSError:
                    pass
            return out
        except ValueError:
            pass
    try:
        bak_raw = _read_bytes_retry(p.with_name(p.name + BAK))
    except FileNotFoundError:
        if missing:
            st["source"] = "default"
            return copy.deepcopy(default)
    except OSError:
        if missing:
            raise
    else:
        try:
            out = json.loads(bak_raw.decode("utf-8"))
            st["source"] = "bak"
            _tell_corrupt(p, True, notify)
            return out
        except ValueError:
            pass
    st["source"] = "unreadable"
    _tell_corrupt(p, False, notify)
    if strict:
        raise CorruptFile(f"{p} and its {BAK} cannot be read as JSON")
    return copy.deepcopy(default)


def is_corrupt(path: Union[str, Path], tries: int = 4, wait_s: float = 0.25) -> bool:
    """True when path exists and does not read as JSON (whatever its .bak holds): for the callers that must fail closed on it. A read
    refused for a moment (PermissionError while OneDrive or a virus scanner holds the file) is tried again up to `tries` times."""
    raw = None
    for i in range(max(tries, 1)):
        try:
            raw = Path(path).read_bytes()
            break
        except FileNotFoundError:
            return False
        except OSError:
            if i == max(tries, 1) - 1:
                return True
            time.sleep(wait_s)
    try:
        json.loads(raw.decode("utf-8"))
        return False
    except ValueError:
        return True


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


def _is_parquet_parse_error(exc: BaseException) -> bool:
    """True for ValueError (ArrowInvalid) or pyarrow 23+ thrift/snappy/footer OSError with errno is None.
    PermissionError, FileNotFoundError, and any OSError with a real OS errno/winerror stay False so callers fail closed."""
    if isinstance(exc, ValueError):
        return True
    if isinstance(exc, OSError):
        return (
            not isinstance(exc, (PermissionError, FileNotFoundError))
            and exc.errno is None
            and getattr(exc, "winerror", None) is None
        )
    return False


def read_parquet_or_aside(path: Union[str, Path], notes: Optional[list] = None, retry_s: float = 0.2):
    """For a cache this process owns and rewrites: the frame, or None when there is none (fetch it whole). A file that does not parse
    (ValueError / ArrowInvalid, or pyarrow 23+ OSError with errno is None) on a second read too is moved aside to <name>.bad-<time> and
    None returned, so the caller fetches again instead of failing every hour. PermissionError, FileNotFoundError, and any OSError with a
    non-None errno are raised: this pass skips the file and must not write it. If the move aside fails, the error is raised."""
    import pandas as pd
    path = Path(path)
    if not path.exists():
        return None
    try:
        return pd.read_parquet(path)
    except (OSError, ValueError) as e:
        if not _is_parquet_parse_error(e):
            raise
        time.sleep(retry_s)                                    # a writer from before F-3 may have been mid-write: read once more
    try:
        return pd.read_parquet(path)
    except (OSError, ValueError) as e:
        if not _is_parquet_parse_error(e):
            raise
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


def write_parquet_atomic(df, path: Union[str, Path], **kwargs) -> None:
    """df.to_parquet(path) that cannot leave a half file at path: written beside it under a name of this write's own, fsync'd, then
    replace_retry. A failed write leaves no file at path and removes its temporary."""
    _write_frame(path, lambda tmp: df.to_parquet(tmp, **kwargs))
