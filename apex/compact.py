"""Losslessly compact closed days of recorded data. Dry-run by default.

python -m apex.compact --root data/hl/tape                                   plan, no writes
python -m apex.compact --root data/hl/tape --apply --min-age-days 2 --backup data/hl/_before_compact/tape
python -m apex.compact --root data/hl/outcomes/trades --format jsonl --apply --min-age-days 2 --backup data/hl/_before_compact/outcomes_trades

tape   <kind>/<YYYY-MM-DD>/<HH>.csv.gz: the recorder's many small gzip members recompressed into one gzip stream at the same
       path, so every reader keeps reading the same CSV bytes. Files saving less than --min-saving are left alone.
jsonl  <YYYY-MM-DD>.jsonl (the outcome trade feed): written as <YYYY-MM-DD>.jsonl.xz, the same bytes in xz. hl_outcomes.load_trades
       reads either, preferring the .jsonl while both exist.
parquet <kind>/<YYYY-MM-DD>/<HH>.parquet: zstd CSV-token columns for apex.tape_io, preserving pandas reader inference.
        Requires days closed at least two days ago; verifies the batch before publication and retains every original.
        See docs/TAPE_COMPACTION.md for reader acceptance checks and measured read-time tradeoffs.

The recorder appends to a past hour whenever the feed replays an old trade, so a closed day is never provably quiet. Both sides
take the operating system lock on <root>/.tape.lock: the recorder (hl_recorder.Tape.flush) for any append to a closed UTC day,
the compactor around each publication. A recorder still running older code takes no lock, so gzip publication also links the
original into --backup first and checks it again afterwards; whole gzip members appended in that window are carried over.
Originals always go to --backup (same drive, never deleted here); without --backup a temporary link is removed after checks.
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import lzma
import os
import tempfile
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta, date
from pathlib import Path

LOCK_NAME = ".tape.lock"
LOCK_WAIT_S = 60.0
CHUNK = 1024 * 1024

if os.name == "nt":
    import msvcrt

    def _try_lock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd):
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd):
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def writer_lock(root, wait=LOCK_WAIT_S):
    """Yields True while this process holds <root>/.tape.lock, False if it could not get it within `wait` seconds.
    The operating system releases it with the handle, so a killed holder leaves nothing to clear."""
    path = Path(root) / LOCK_NAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        yield False
        return
    held = False
    try:
        stop = time.monotonic() + wait
        while True:
            try:
                _try_lock(fd)
                held = True
                break
            except OSError:
                if time.monotonic() >= stop:
                    break
                time.sleep(0.02)
        yield held
    finally:
        if held:
            with contextlib.suppress(OSError):
                _unlock(fd)
        os.close(fd)


def _signature(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _codec(path):
    name = path.name.removesuffix(".orig")     # the original's temporary link: .<name>.orig
    if name.endswith(".tmp"):                  # a temporary: <final name>.<random>.tmp
        name = name.rsplit(".", 2)[0]
    return "xz" if name.endswith(".xz") else ("gz" if name.endswith(".gz") else "raw")


def _open(path):
    return {"xz": lzma.open, "gz": gzip.open, "raw": open}[_codec(path)](path, "rb")


def _digest(path):
    h, size = hashlib.sha256(), 0
    with _open(path) as src:
        while chunk := src.read(CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _digest_prefix(path, n):
    """Digest of the first n content bytes: the live file holds the original whole even if a writer appended since."""
    h, left = hashlib.sha256(), n
    with _open(path) as src:
        while left and (chunk := src.read(min(CHUNK, left))):
            h.update(chunk)
            left -= len(chunk)
    return h.hexdigest() if not left else None


def _compress(source, temporary):
    """Content of source (decompressed when gzip) into temporary: one gzip stream for tape, xz for jsonl (named *.jsonl.xz.*)."""
    h, size = hashlib.sha256(), 0
    with _open(source) as src, open(temporary, "wb") as raw:
        if _codec(temporary) == "xz":
            dst = lzma.LZMAFile(raw, "wb", preset=6)
        else:
            dst = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9)
        with dst:
            while chunk := src.read(CHUNK):
                h.update(chunk)
                size += len(chunk)
                dst.write(chunk)
        raw.flush()
        os.fsync(raw.fileno())
    return h.hexdigest(), size


def _retry(fn, tries=50):
    """Windows refuses to rename over or away a file another process has open, as a reader may for a moment."""
    for i in range(tries):
        try:
            return fn()
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.1)


@contextmanager
def _lock(root):
    path = root / ".compact.lock"
    # Never take over another compactor's lock automatically.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        fd = None
        yield
    finally:
        if fd is not None:
            os.close(fd)
        path.unlink()


def _old_enough(d, now, quiet_seconds, min_age_days):
    if d >= now.date():
        return False
    closed = datetime.combine(d + timedelta(days=1), datetime.min.time(), timezone.utc)
    return (now - closed).total_seconds() >= max(quiet_seconds, min_age_days * 86400)


def _day(name):
    try:
        d = date.fromisoformat(name)
    except ValueError:
        return None
    return d if d.isoformat() == name else None


def _candidates(root, now, quiet_seconds, min_age_days=0):
    # Only the recorder's exact kind/day/hour layout. Do not follow directory symlinks.
    if not root.exists():
        return
    for kind in sorted(root.iterdir()):
        if kind.is_symlink() or not kind.is_dir():
            continue
        for day in sorted(kind.iterdir()):
            if day.is_symlink() or not day.is_dir():
                continue
            d = _day(day.name)
            if d is None or not _old_enough(d, now, quiet_seconds, min_age_days):
                continue
            for p in sorted(day.glob("*.csv.gz")):
                hour = p.name.removesuffix(".csv.gz")
                if (p.is_symlink() or not p.is_file() or len(hour) != 2 or not hour.isdecimal()
                        or not 0 <= int(hour) < 24):
                    continue
                if now.timestamp() - p.stat().st_mtime >= quiet_seconds:
                    yield p


def _jsonl_candidates(root, now, quiet_seconds, min_age_days=0):
    if not root.exists():
        return
    for p in sorted(root.glob("*.jsonl")):
        d = _day(p.name.removesuffix(".jsonl"))
        if p.is_symlink() or not p.is_file() or d is None or not _old_enough(d, now, quiet_seconds, min_age_days):
            continue
        if now.timestamp() - p.stat().st_mtime >= quiet_seconds:
            yield p


def _carry_late_members(original, live, from_byte):
    """Whole gzip members an unlocked writer appended to the original after the last check, appended to the live file."""
    with open(original, "rb") as f:
        f.seek(from_byte)
        tail = f.read()
    gzip.decompress(tail)                  # complete members only, or this raises and the file is reported
    with open(live, "ab") as f:
        f.write(tail)
        f.flush()
        os.fsync(f.fileno())
    return len(tail)


def _publish_tape(source, tmp, before, backup, row, wait):
    """Under the shared lock: link the original aside, replace it, then prove the live file holds all of the original,
    including members an unlocked (older) recorder appended after the last check. The original is only ever unlinked
    when that proof holds and no --backup was asked for."""
    keep = backup / source.parent.parent.name / source.parent.name / source.name if backup else None
    link = keep or source.with_name(f".{source.name}.orig")          # not *.csv.gz, so no reader sees it
    if link.exists():
        raise RuntimeError(f"{link} already exists")
    link.parent.mkdir(parents=True, exist_ok=True)
    with writer_lock(source.parent.parent.parent, wait) as held:
        if not held:
            raise RuntimeError("the tape lock is held; retry later")
        if _signature(source) != before:
            raise RuntimeError("source changed before publication")
        os.link(source, link)
        try:
            _retry(lambda: os.replace(tmp, source))
        except BaseException:
            link.unlink(missing_ok=True)
            raise
        try:
            if _signature(link)[2] != before[2]:
                row["late_append_bytes"] = _carry_late_members(link, source, before[2])
            original = _digest(link)
            if _digest_prefix(source, original[1]) != original[0]:
                raise RuntimeError("live file does not hold the original")
        except BaseException:
            row["original_kept_at"] = str(link)
            raise
    if keep is None:
        link.unlink()
    else:
        row["backup"] = str(keep)


def _publish_jsonl(source, tmp, before, expected, backup, row, wait):
    """Publish the .xz beside the original, then move the original aside. A reader seeing both reads the .jsonl only."""
    out = source.with_name(source.name + ".xz")
    keep = backup / source.name if backup else None
    if keep is not None and keep.exists():
        raise RuntimeError(f"{keep} already exists")
    with writer_lock(source.parent, wait) as held:
        if not held:
            raise RuntimeError("the lock is held; retry later")
        if _signature(source) != before:
            raise RuntimeError("source changed before publication")
        if out.exists() and _digest(out) != expected:
            raise RuntimeError(f"{out.name} exists with other content")
        _retry(lambda: os.replace(tmp, out))
        if keep is not None:
            keep.parent.mkdir(parents=True, exist_ok=True)
            _retry(lambda: os.replace(source, keep))
            if _signature(keep)[2:] != before[2:] or _digest(keep) != expected:
                raise RuntimeError(f"the original moved to {keep} changed")
            row["backup"] = str(keep)
    row["published"] = out.name


def run(root=Path("data/hl/tape"), *, apply=False, now=None, quiet_seconds=3600, min_age_days=0, backup=None,
        fmt="tape", min_saving=0.0, lock_wait=LOCK_WAIT_S):
    if fmt == "parquet":
        return run_parquet(root, apply=apply, now=now, quiet_seconds=quiet_seconds,
                           min_age_days=min_age_days, backup=backup, lock_wait=lock_wait)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must include a timezone")
    now = now.astimezone(timezone.utc)
    if quiet_seconds < 0 or min_age_days < 0 or not 0 <= min_saving < 1:
        raise ValueError("quiet_seconds and min_age_days must be nonnegative, min_saving in [0, 1)")
    if fmt not in ("tape", "jsonl"):
        raise ValueError("fmt is tape or jsonl")
    root = Path(root).resolve()
    backup = Path(backup).resolve() if backup else None
    if backup is not None and (backup == root or root in backup.parents):
        raise ValueError("backup must be outside root, where no reader looks")
    report = {"apply": apply, "format": fmt, "files": [], "reclaimed_bytes": 0, "potential_saving_bytes": 0, "freeable_bytes": 0}
    candidates = _candidates if fmt == "tape" else _jsonl_candidates

    def process():
        for source in candidates(root, now, quiet_seconds, min_age_days):
            row = {"path": source.relative_to(root).as_posix()}
            tmp = None
            try:
                before = _signature(source)
                suffix = ".xz" if fmt == "jsonl" else ""
                # A dry run writes nothing beside the data: its trial copy goes to the system temp folder.
                fd, name = tempfile.mkstemp(prefix=source.name + suffix + ".", suffix=".tmp", dir=source.parent if apply else None)
                os.close(fd)
                tmp = Path(name)
                expected = _compress(source, tmp)
                if _digest(tmp) != expected:
                    raise RuntimeError("recompressed content validation failed")
                after = tmp.stat().st_size
                if _signature(source) != before:
                    raise RuntimeError("source changed during recompression")
                saving = max(0, before[2] - after)
                row.update(before_bytes=before[2], after_bytes=after, sha256=expected[0], content_bytes=expected[1])
                if saving <= before[2] * min_saving or not saving:
                    row["status"] = "unchanged"
                    continue
                report["potential_saving_bytes"] += saving
                if not apply:
                    row["status"] = "planned"
                    continue
                os.chmod(tmp, source.stat().st_mode)
                if fmt == "tape":
                    _publish_tape(source, tmp, before, backup, row, lock_wait)
                else:
                    _publish_jsonl(source, tmp, before, expected, backup, row, lock_wait)
                tmp = None
                row["status"] = "written"
                report["reclaimed_bytes"] += saving
                if "backup" in row:
                    report["freeable_bytes"] += before[2]
            except (OSError, EOFError, ValueError, RuntimeError, lzma.LZMAError, zlib.error) as exc:
                row.update(status="error", error=f"{type(exc).__name__}: {exc}")
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                report["files"].append(row)

    if apply and root.exists():
        with _lock(root):
            process()
    else:
        process()
    return report


def _verify_parquet(source, target):
    """Digest every tape reader's input contract, including column projections.

    Downstream strategy code is unchanged. Keep this inventory in sync with the
    tape reader call sites; low_memory changes pandas mixed-type inference.
    """
    from apex.tape_io import csv_bytes, frame_digest
    import io
    import pandas as pd
    source_csv, target_csv = csv_bytes(source), csv_bytes(target)
    kind = source.parent.parent.name
    contracts = {
        "hl_recorder.read_tape": {}, "hl_capacity._read": {},
        "tape_lab._read": {"low_memory": False},
        "maker_exec.Tape._load": {"low_memory": False},
    }
    if kind == "bbo":
        contracts.update({"exec_meter.Mids": {}, "xyz_orb.quote_spread": {"low_memory": False}})
    if kind == "book":
        contracts.update({"hl_xyz.report_costs": {}, "fund.xyz_shadow.record_fade_costs": {},
                          "hl_status.untaped_targets": {"usecols": ["coin"]},
                          "hl_refill.books": {"usecols": ["time", "coin", "side", "level", "px", "sz"]}})
    if kind == "trades":
        contracts.update({"hl_refill.trades": {"usecols": ["time", "coin", "side", "px", "sz", "tid"]},
                          "xyz_orb.bars_from_tape": {"low_memory": False, "usecols": ["time", "coin", "px", "sz", "tid"]}})
    if kind == "ctx":
        contracts["hl_capacity.day_volumes"] = {"usecols": ["coin", "day_ntl"]}
    digests = {}
    # Identical options need parsing only once per side, not once per consumer.
    cache = {}
    for name, options in contracts.items():
        key = json.dumps(options, sort_keys=True)
        if key not in cache:
            a = pd.read_csv(io.BytesIO(source_csv), **options)
            b = pd.read_csv(io.BytesIO(target_csv), **options)
            pd.testing.assert_frame_equal(a, b, check_exact=True)
            left, right = frame_digest(a), frame_digest(b)
            if left != right:
                raise ValueError(f"reader digest mismatch: {name}")
            cache[key] = left
        digests[name] = cache[key]
    # ops_audit uses DictReader and retains lexical distinctions (e.g. blank vs NA).
    import csv
    def rows_digest(raw):
        h = hashlib.sha256()
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8"), newline="")):
            h.update(json.dumps(row, sort_keys=True).encode())
        return h.hexdigest()
    if source_csv == target_csv:
        left = right = hashlib.sha256(source_csv).hexdigest()
    else:
        left, right = rows_digest(source_csv), rows_digest(target_csv)
    if left != right:
        raise ValueError("ops_audit reader digest mismatch")
    digests["ops_audit.tape_audit"] = left
    return digests


def run_parquet(root, *, apply=False, now=None, quiet_seconds=3600,
                min_age_days=2, backup=None, lock_wait=LOCK_WAIT_S):
    """Preflight the complete batch before any publication; retain all originals.

    Existing parquet plus CSV is either a recovered interrupted publication or a
    late tail. Leave both alone: the reader resolves it without counting twice.
    """
    from apex.tape_io import write_parquet, read_path
    root = Path(root).resolve()
    backup = Path(backup).resolve() if backup else None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or quiet_seconds < 0 or min_age_days < 0:
        raise ValueError("UTC-aware now and nonnegative ages required")
    now = now.astimezone(timezone.utc)
    if apply and backup is None:
        raise ValueError("parquet apply requires backup")
    if backup and (backup == root or root in backup.parents):
        raise ValueError("backup must be outside root")
    report = dict(apply=apply, format="parquet", files=[], reclaimed_bytes=0,
                  potential_saving_bytes=0, freeable_bytes=0)
    # A temporary on the same volume makes each final publication atomic.
    with _lock(root) if apply else contextlib.nullcontext():
        with tempfile.TemporaryDirectory(prefix="tape-parquet-", dir=root.parent if apply else None) as stage:
            prepared = []
            for source in _candidates(root, now, quiet_seconds, max(2, min_age_days)):
                if source.parent.parent.name not in ("bbo", "book", "ctx", "trades"):
                    continue
                row = {"path": source.relative_to(root).as_posix()}
                report["files"].append(row)
                out = source.with_name(source.name[:2] + ".parquet")
                if out.exists():
                    row["status"] = "existing_parquet_with_csv"
                    continue
                try:
                    before = _signature(source)
                    tmp = Path(stage) / source.relative_to(root).with_name(out.name)
                    tmp.parent.mkdir(parents=True, exist_ok=True)
                    write_parquet(source, tmp)
                    with open(tmp, "rb+") as f:
                        os.fsync(f.fileno())
                    row["reader_digests"] = _verify_parquet(source, tmp)
                    # One warm-cache read per side; report actual elapsed wall time.
                    start = time.perf_counter()
                    read_path(source)
                    row["csv_read_s"] = time.perf_counter() - start
                    start = time.perf_counter()
                    read_path(tmp)
                    row["parquet_read_s"] = time.perf_counter() - start
                    if _signature(source) != before:
                        raise RuntimeError("source changed during parquet preparation")
                    after = tmp.stat().st_size
                    row.update(before_bytes=before[2], after_bytes=after,
                               ratio=after / before[2], status="planned" if after < before[2] else "unchanged")
                    if after >= before[2]:
                        tmp.unlink()
                        continue
                    report["potential_saving_bytes"] += before[2] - after
                    # Separate generation: previous gzip compaction originals are never overwritten.
                    keep = backup / "parquet" / source.relative_to(root) if backup else None
                    if keep and keep.exists():
                        raise RuntimeError(f"backup already exists: {keep}")
                    prepared.append((source, tmp, out, before, keep, row))
                except Exception as exc:
                    row.update(status="error", error=f"{type(exc).__name__}: {exc}")
            if not apply or any(r["status"] == "error" for r in report["files"]):
                return report
            # Batch-wide stability check before moving the first source.
            if any(_signature(s) != sig for s, _, _, sig, _, _ in prepared):
                raise RuntimeError("source changed after batch verification; nothing published")
            for source, tmp, out, before, keep, row in prepared:
                try:
                    with writer_lock(root, lock_wait) as held:
                        if not held or _signature(source) != before:
                            raise RuntimeError("writer lock unavailable or source changed")
                        if out.exists():
                            raise RuntimeError("parquet appeared during preparation")
                        keep.parent.mkdir(parents=True, exist_ok=True)
                        if keep.exists():
                            raise RuntimeError("backup appeared during preparation")
                        os.utime(tmp, ns=(source.stat().st_atime_ns, before[3]))
                        _retry(lambda: os.replace(tmp, out))
                        # Until the move succeeds, readers prefer the original prefix.
                        if _signature(source) != before:
                            raise RuntimeError("source changed before backup move; original retained")
                        _retry(lambda: os.rename(source, keep))
                        if _signature(keep)[2:] != before[2:]:
                            # Recover an old unlocked writer's append without dropping rows.
                            _retry(lambda: os.rename(keep, source))
                            raise RuntimeError("source changed during move; restored original")
                        row.update(status="written", backup=str(keep))
                        report["reclaimed_bytes"] += before[2] - row["after_bytes"]
                        report["freeable_bytes"] += before[2]
                except Exception as exc:
                    row.update(status="error", error=f"{type(exc).__name__}: {exc}")
                    break
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("data/hl/tape"))
    parser.add_argument("--format", dest="fmt", choices=["tape", "jsonl", "parquet"], default="tape")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--min-age-days", type=float, default=2.0, help="days since a day closed before it is compacted")
    parser.add_argument("--min-saving", type=float, default=0.05, help="leave a file alone unless this share of it is saved")
    parser.add_argument("--backup", type=Path, help="where originals go, on the same drive and outside --root")
    parser.add_argument("--summary", action="store_true", help="print totals only")
    args = parser.parse_args()
    if args.apply and args.backup is None:
        parser.error("--apply needs --backup: originals are kept until the owner deletes them")
    result = run(args.root, apply=args.apply, min_age_days=args.min_age_days, backup=args.backup, fmt=args.fmt,
                 min_saving=args.min_saving)
    if args.summary:
        st = {}
        for r in result["files"]:
            st[r["status"]] = st.get(r["status"], 0) + 1
        result = {k: v for k, v in result.items() if k != "files"} | {
            "statuses": st, "before_bytes": sum(r.get("before_bytes", 0) for r in result["files"]),
            "errors": [r for r in result["files"] if r["status"] == "error"][:20]}
    print(json.dumps(result, indent=2))
    if any(r["status"] == "error" for r in result.get("files", [])) or result.get("errors"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
