"""Checksummed local recovery bundles. Creation fails if selected source files change.

python -m apex.recovery create --out reports/recovery.zip
python -m apex.recovery verify reports/recovery.zip
python -m apex.recovery restore reports/recovery.zip reports/restored-check
No upload, deletion, runner startup or broker call is performed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

DEFAULTS = ("apex", "configs", "docs", "scripts", "tests", "deploy", "pyproject.toml", "README.md", "AGENTS.md",
            "state/ledger", "state/hl_core_exec", "state/crypto_book", "state/desk", "state/fund")
# Audit Y16: include state/mainnet operational records (book/risk.json, sent_cloids.jsonl) when present, while NEVER backing up arming flags or keys.
OPTIONAL_DEFAULTS = ("state/mainnet",)
MAINNET_EXCLUDED = frozenset({
    "state/mainnet/ARMED",
    "state/mainnet/ARMED.host",
    "state/mainnet/server_key.json",
    "state/mainnet/run.ps1",
})
DENIED = {".git", ".aws", ".codex", ".claude", "__pycache__"}


def _safe(name):
    p = PurePosixPath(name)
    if not name or p.is_absolute() or "\\" in name or ":" in name or any(x in ("..", ".", "") for x in name.split("/")):
        raise ValueError(f"unsafe archive path: {name}")
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
        prefix + n for prefix in ("COM", "LPT") for n in "123456789¹²³"}
    for part in p.parts:
        if (part.endswith((".", " ")) or any(ord(c) < 32 or c in '<>"|?*' for c in part)
                or part.split(".", 1)[0].upper() in reserved):
            raise ValueError(f"unsafe portable archive path: {name}")
    return p


def _signature(path):
    s = path.stat()
    return s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino


def _collect(root, includes):
    found, excluded = {}, []
    for item in includes:
        _safe(item)
        source = root / item
        if not source.exists():
            raise FileNotFoundError(source)
        candidates = [source] if source.is_file() else source.rglob("*")
        for p in candidates:
            rel = p.relative_to(root)
            ancestry = [root.joinpath(*rel.parts[:i]) for i in range(1, len(rel.parts)+1)]
            if (not p.resolve().is_relative_to(root) or any(a.is_symlink() or
                    getattr(a.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                    for a in ancestry)):
                raise ValueError(f"symlink source refused: {rel}")
            if not p.is_file():
                continue
            if (any(x.casefold() in DENIED or x.casefold().startswith(".env") for x in rel.parts)
                    or p.suffix.lower() in (".key", ".pem", ".pyc", ".tmp", ".lock")
                    or rel.as_posix().startswith("state/testnet/")
                    or rel.as_posix() in MAINNET_EXCLUDED):
                excluded.append(rel.as_posix())
                continue
            found[rel.as_posix()] = _signature(p)
    return found, sorted(set(excluded))


def create(root, output, includes=DEFAULTS):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists():
        raise FileExistsError(output)
    effective = list(includes)
    if includes == DEFAULTS:
        for opt in OPTIONAL_DEFAULTS:
            if (root / opt).exists() and opt not in effective:
                effective.append(opt)
    before, excluded = _collect(root, effective)
    if not before:
        raise ValueError("empty recovery selection")
    if output.is_relative_to(root) and output.relative_to(root).as_posix() in before:
        raise ValueError("output is part of source selection")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=output.parent, suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    manifest = {"version": 1, "created": datetime.now(timezone.utc).isoformat(),
                "includes": list(effective), "excluded": excluded, "files": {}}
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for rel in sorted(before):
                h, count = hashlib.sha256(), 0
                with (root / rel).open("rb") as src, archive.open(rel, "w", force_zip64=True) as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                        h.update(chunk)
                        count += len(chunk)
                manifest["files"][rel] = {"sha256": h.hexdigest(), "bytes": count}
            archive.writestr("MANIFEST.json", json.dumps(manifest, sort_keys=True))
        after, _ = _collect(root, effective)
        if after != before:
            raise RuntimeError("source changed during backup; retry in a quiet interval")
        # Windows ctime is creation time: metadata alone misses content edits with preserved mtime.
        for rel, expected in manifest["files"].items():
            h = hashlib.sha256()
            with (root / rel).open("rb") as src:
                while chunk := src.read(1024 * 1024):
                    h.update(chunk)
            if h.hexdigest() != expected["sha256"] or _signature(root / rel) != before[rel]:
                raise RuntimeError("source changed during backup content verification")
        if _collect(root, effective)[0] != before:
            raise RuntimeError("source changed during final backup verification")
        verify(tmp)
        with tmp.open("r+b") as src:
            os.fsync(src.fileno())
        # Same-filesystem hard link publishes the complete file exclusively, without overwrite.
        os.link(tmp, output)
        return {"archive": str(output), "files": len(before), "bytes": sum(x[0] for x in before.values()),
                "excluded": excluded, "status": "verified"}
    finally:
        tmp.unlink(missing_ok=True)


def verify(archive):
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if len(names) != len(set(names)) or "MANIFEST.json" not in names:
            raise ValueError("missing manifest or duplicate members")
        if z.getinfo("MANIFEST.json").file_size > 16 * 1024 * 1024:
            raise ValueError("manifest too large")
        m = json.loads(z.read("MANIFEST.json"))
        if m.get("version") != 1 or not isinstance(m.get("files"), dict):
            raise ValueError("unsupported manifest")
        if set(names) != set(m["files"]) | {"MANIFEST.json"}:
            raise ValueError("archive members differ from manifest")
        normalized = {n.casefold() for n in names}
        if len(normalized) != len(names):
            raise ValueError("case-insensitive archive path collision")
        for n in normalized:
            if any(str(parent) in normalized for parent in PurePosixPath(n).parents if str(parent) != "."):
                raise ValueError("archive file/directory collision")
        for name, expected in m["files"].items():
            _safe(name)
            info = z.getinfo(name)
            if info.file_size != expected["bytes"] or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"invalid member: {name}")
            h = hashlib.sha256()
            with z.open(name) as src:
                while chunk := src.read(1024 * 1024):
                    h.update(chunk)
            if h.hexdigest() != expected["sha256"]:
                raise ValueError(f"checksum mismatch: {name}")
        return m


def restore(archive, destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise FileExistsError(destination)
    manifest = verify(archive)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="restore-", dir=destination.parent))
    try:
        with zipfile.ZipFile(archive) as z:
            for name, expected in manifest["files"].items():
                p = stage / name
                p.parent.mkdir(parents=True, exist_ok=True)
                h = hashlib.sha256()
                with z.open(name) as src, p.open("xb") as dst:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                        h.update(chunk)
                if p.stat().st_size != expected["bytes"] or h.hexdigest() != expected["sha256"]:
                    raise ValueError(f"restore validation failed: {name}")
        if destination.exists():
            raise FileExistsError(destination)
        os.rename(stage, destination)
        return {"destination": str(destination), "files": len(manifest["files"]), "status": "restored and verified"}
    finally:
        if stage.exists():
            if stage.resolve().parent != destination.parent or not stage.name.startswith("restore-"):
                raise RuntimeError("refusing cleanup outside the restore staging directory")
            shutil.rmtree(stage)  # exclusively our unpublished temporary directory


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create")
    c.add_argument("--root", type=Path, default=Path("."))
    c.add_argument("--out", required=True, type=Path)
    c.add_argument("--include", action="append")
    v = sub.add_parser("verify")
    v.add_argument("archive", type=Path)
    r = sub.add_parser("restore")
    r.add_argument("archive", type=Path)
    r.add_argument("destination", type=Path)
    a = p.parse_args()
    if a.cmd == "create":
        result = create(a.root, a.out, a.include or DEFAULTS)
        result["excluded_count"] = len(result.pop("excluded"))
    elif a.cmd == "restore":
        result = restore(a.archive, a.destination)
    else:
        m = verify(a.archive)
        result = {"status": "verified", "files": len(m["files"])}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
