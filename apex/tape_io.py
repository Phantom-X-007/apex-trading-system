"""Hourly tape access. Parquet stores CSV tokens, preserving pandas inference exactly.

The recorder may recreate a CSV after compaction. That file is a tail, unless
it still contains the original prefix (publication interrupted before moving it).
No replay deduplication belongs here; existing research readers own that policy.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import time
import zlib
from pathlib import Path

import pandas as pd

META = b"apex.tape.csv.v1"


def hour_paths(root, kind, day=None, hour=None):
    """One existing path per logical hour, chronologically; CSV wins ties."""
    folder = Path(root) / kind
    if day is not None:
        folder /= str(day)
    pattern = "*/*" if day is None else "*"
    found = {}
    for suffix in (".parquet", ".csv.gz"):
        for p in folder.glob(pattern + suffix):
            h = p.name.removesuffix(suffix)
            if len(h) == 2 and h.isdecimal() and 0 <= int(h) < 24:
                if hour is None or h == f"{int(hour):02d}":
                    found[(p.parent.name, h)] = p
    return [found[k] for k in sorted(found)]


def hour_path(root, kind, day, hour):
    paths = hour_paths(root, kind, day, hour)
    return paths[0] if paths else Path(root) / kind / str(day) / f"{int(hour):02d}.csv.gz"


def hour_signature(root, kind, day, hour):
    """Cache identity includes the immutable base and any mutable CSV tail."""
    base = Path(root) / kind / str(day) / f"{int(hour):02d}"
    result = []
    for suffix in (".parquet", ".csv.gz"):
        try:
            stat = base.with_name(base.name + suffix).stat()
        except FileNotFoundError:
            continue
        result.append([suffix, stat.st_mtime_ns, stat.st_size])
    return result or None


def _csv_path(path):
    return Path(path).with_name(Path(path).name[:2] + ".csv.gz")


def _parquet_path(path):
    return Path(path).with_name(Path(path).name[:2] + ".parquet")


def _encode(columns, rows):
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(columns)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def csv_bytes(path):
    """Logical CSV, including a late tail, or the authoritative original."""
    source, parquet = _csv_path(path), _parquet_path(path)
    try:
        with source.open("rb") as f:
            import os
            stat = os.fstat(f.fileno())
            source_id = [stat.st_dev, stat.st_ino]
            tail = gzip.decompress(f.read())
    except FileNotFoundError:
        tail, source_id = None, None
    if not parquet.exists():
        if tail is None:
            raise FileNotFoundError(source)
        return tail
    import pyarrow.parquet as pq                      # only when a parquet hour exists: most callers never need it
    table = pq.read_table(parquet)
    meta = json.loads(table.schema.metadata[META])
    if tail is not None:
        if source_id == meta["source_id"]:
            if hashlib.sha256(tail[:meta["bytes"]]).hexdigest() != meta["sha256"]:
                raise ValueError("original CSV prefix changed after parquet preparation")
            return tail
    columns = table.column_names
    rows = table.to_pandas().itertuples(index=False, name=None)
    base = _encode(columns, rows)
    if tail is None:
        return base
    reader = csv.reader(io.StringIO(tail.decode("utf-8"), newline=""))
    if next(reader, None) != columns:
        raise ValueError("late tape tail has different columns")
    return base + _encode(columns, reader).split(b"\r\n", 1)[1]


def read_path(path, **kwargs):
    """Read a logical hour, with the caller's original pandas CSV options."""
    if not _parquet_path(path).exists():
        try:
            return pd.read_csv(_csv_path(path), **kwargs)
        except FileNotFoundError:
            if not _parquet_path(path).exists():
                raise
    return pd.read_csv(io.BytesIO(csv_bytes(path)), **kwargs)


def read_hour(root, kind, day, hour, **kwargs):
    return read_path(hour_path(root, kind, day, hour), **kwargs)


def write_parquet(source, target):
    """Write a verified lexical table; never round floats or infer wallet/ID types."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    raw = csv_bytes(source)
    reader = csv.reader(io.StringIO(raw.decode("utf-8"), newline=""))
    columns = next(reader)
    if not columns or len(set(columns)) != len(columns):
        raise ValueError("tape requires unique column names")
    values = [[] for _ in columns]
    for row in reader:
        if len(row) != len(columns):
            raise ValueError("malformed tape row")
        for dest, value in zip(values, row):
            dest.append(value)
    table = pa.Table.from_arrays([pa.array(v, type=pa.string()) for v in values], names=columns)
    stat = Path(source).stat()
    meta = {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "source_id": [stat.st_dev, stat.st_ino]}
    table = table.replace_schema_metadata({META: json.dumps(meta).encode()})
    pq.write_table(table, target, compression="zstd", compression_level=19,
                   use_dictionary=Path(source).parent.parent.name == "trades")


def frame_digest(frame):
    """Include values, order, columns, dtype and index in the verification digest."""
    h = hashlib.sha256()
    h.update(repr((list(frame.columns), [str(t) for t in frame.dtypes],
                   type(frame.index).__name__, frame.index.names, str(frame.index.dtype))).encode())
    h.update(pd.util.hash_pandas_object(frame, index=True).values.tobytes())
    return h.hexdigest()


def ensure_clean_gzip_tail(path: Path, *, chunk_size: int = 65536) -> str:
    """Verify an existing `.gz` file ends on a complete, CRC-verified gzip member.

    Appending a fresh gzip member after a truncated or corrupt tail poisons all
    subsequent members of the hour/day file for streaming readers (`gzip.open`).
    Returns:
      - 'absent'   if `path` does not exist;
      - 'clean'    if every byte of `path` belongs to complete gzip members;
      - 'salvaged' if a valid prefix of complete members existed before a corrupt/truncated
                   tail (atomically rewrites `path` to retain only the clean prefix);
      - 'rotated'  if zero complete members existed (0-byte file unlinked; non-empty
                   corrupt file moved aside to `<name>.corrupt.<ts>.<pid>`).
    """
    p = Path(path)
    if not p.exists():
        return "absent"
    raw = p.read_bytes()
    total = len(raw)
    if total == 0:
        p.unlink(missing_ok=True)
        return "rotated"

    mv = memoryview(raw)
    pos = 0
    good_end = 0
    while pos < total:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        cursor = pos
        failed = False
        while cursor < total and not decomp.eof:
            end = min(cursor + chunk_size, total)
            try:
                decomp.decompress(mv[cursor:end])
            except (zlib.error, EOFError):
                failed = True
                break
            cursor = end
        if failed:
            break
        try:
            decomp.flush()
        except (zlib.error, EOFError):
            break
        if not decomp.eof:
            break
        member_end = cursor - len(decomp.unused_data)
        if member_end <= pos:
            break
        pos = member_end
        good_end = pos

    if good_end == total:
        return "clean"

    if good_end > 0:
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{time.time_ns()}.salvage.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(mv[:good_end])
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return "salvaged"

    corrupt = p.with_name(f"{p.name}.corrupt.{int(time.time())}.{os.getpid()}")
    if corrupt.exists():
        corrupt = p.with_name(f"{p.name}.corrupt.{time.time_ns()}.{os.getpid()}")
    os.replace(p, corrupt)
    return "rotated"
