"""Losslessly recompress quiescent, closed-day hourly tape files. Dry-run by default.

python -m apex.compact --root data/hl/tape
python -m apex.compact --root data/hl/tape --apply
The recorder must not append to selected old days during --apply. Its active UTC day
is always excluded; a stat check detects changes during preparation but is not a writer lock.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta, date
from pathlib import Path


def _signature(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _digest(path):
    h, size = hashlib.sha256(), 0
    with gzip.open(path, "rb") as src:
        while chunk := src.read(1024 * 1024):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _compress(source, temporary):
    h, size = hashlib.sha256(), 0
    with gzip.open(source, "rb") as src, open(temporary, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as dst:
            while chunk := src.read(1024 * 1024):
                h.update(chunk)
                size += len(chunk)
                dst.write(chunk)
        raw.flush()
        os.fsync(raw.fileno())
    return h.hexdigest(), size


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


def _candidates(root, now, quiet_seconds):
    # Only the recorder's exact kind/day/hour layout. Do not follow directory symlinks.
    if not root.exists():
        return
    for kind in sorted(root.iterdir()):
        if kind.is_symlink() or not kind.is_dir():
            continue
        for day in sorted(kind.iterdir()):
            if day.is_symlink() or not day.is_dir():
                continue
            try:
                d = date.fromisoformat(day.name)
            except ValueError:
                continue
            if d.isoformat() != day.name or d >= now.date():
                continue
            closed = datetime.combine(d + timedelta(days=1), datetime.min.time(), timezone.utc)
            if (now - closed).total_seconds() < quiet_seconds:
                continue
            for p in sorted(day.glob("*.csv.gz")):
                hour = p.name.removesuffix(".csv.gz")
                if (p.is_symlink() or not p.is_file() or len(hour) != 2 or not hour.isdecimal()
                        or not 0 <= int(hour) < 24):
                    continue
                if now.timestamp() - p.stat().st_mtime >= quiet_seconds:
                    yield p


def run(root=Path("data/hl/tape"), *, apply=False, now=None, quiet_seconds=3600):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must include a timezone")
    now = now.astimezone(timezone.utc)
    if quiet_seconds < 0:
        raise ValueError("quiet_seconds must be nonnegative")
    root = Path(root).resolve()
    report = {"apply": apply, "files": [], "reclaimed_bytes": 0, "potential_saving_bytes": 0}

    def process():
        for source in _candidates(root, now, quiet_seconds):
            row = {"path": source.relative_to(root).as_posix()}
            tmp = None
            try:
                before = _signature(source)
                # Dry-run validates the source and estimates nothing from invented compression ratios.
                if not apply:
                    digest, size = _digest(source)
                    if _signature(source) != before:
                        raise RuntimeError("source changed during validation")
                    row.update(status="planned", before_bytes=before[2], sha256=digest, content_bytes=size)
                else:
                    fd, name = tempfile.mkstemp(prefix=source.name + ".", suffix=".tmp", dir=source.parent)
                    os.close(fd)
                    tmp = Path(name)
                    expected = _compress(source, tmp)
                    if _digest(tmp) != expected:
                        raise RuntimeError("recompressed content validation failed")
                    after = tmp.stat().st_size
                    if _signature(source) != before:
                        raise RuntimeError("source changed during recompression")
                    saving = max(0, before[2] - after)
                    report["potential_saving_bytes"] += saving
                    row.update(before_bytes=before[2], after_bytes=after, sha256=expected[0], content_bytes=expected[1])
                    if saving:
                        os.chmod(tmp, source.stat().st_mode)
                        os.replace(tmp, source)
                        tmp = None
                        row["status"] = "written"
                        report["reclaimed_bytes"] += saving
                    else:
                        row["status"] = "unchanged"
            except (OSError, EOFError, ValueError, RuntimeError) as exc:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("data/hl/tape"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    result = run(args.root, apply=args.apply)
    print(json.dumps(result, indent=2))
    if any(r["status"] == "error" for r in result["files"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
