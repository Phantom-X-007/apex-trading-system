"""Copy the forward evidence off this PC: state/ (minus anything testnet, locks and compaction backups) to the `evidence`
branch of the project's own private GitHub repository.

Why: state/ is git-ignored, so the forward ledger, the paper journals and every forward recorder's output lived only on
this disk, on a PC with a CPU that logs corrected machine-check errors. The ledger's Bitcoin time-stamps prove when a
hash existed, not what the lines said; lose the disk and the record is gone.

It works in its own repository (default C:\\Users\\User\\apex-evidence, ~/apex-evidence off Windows, or APEX_EVIDENCE_DIR), never in the
trading checkout, and commits only when something changed. The branch holds data only, no code. Nothing in the top-level
state/testnet* folders is ever copied (the testnet launcher with its key, the gear and the keepalive's files), nor any *.ps1, .env, .key or
.pem file, nor a file with run.ps1 or .env anywhere in its name, nor the app's token* files and team links. The testnet runners' own
records (state/hl_core_exec/<runner>/testnet/: journal, fills, owned positions, reconcile, in-flight orders, exchange stops) are copied
since 2026-11-21 (audit Y08): they are the only record of real fills, which the mainnet decision rests on, and hold no key (the runner
reads its key from the environment); the account's public address is in them, and the evidence repository is private.
A file over 50 MB is copied gzip-compressed as <name>.evidence.gz when that fits under 50 MB (audit Y09: the ledger grows about 0.34 MiB a day and
passes 50 MB around 2027-04); manifest.json lists those under "compressed", and `--unpack <folder>` restores every *.evidence.gz in a
state folder, wherever it was copied to. Only a file that is
still over 50 MB compressed is left out.
The remote is the trading checkout's origin, or APEX_EVIDENCE_REMOTE (a server, whose checkout came from a git bundle, sets it).

    python scripts/evidence_backup.py                 dry run: what would be copied, and how much
    python scripts/evidence_backup.py --push          copy, commit and push to the `evidence` branch
    python scripts/evidence_backup.py --push --if-due the keepalive's call, every 15 minutes: does nothing (and prints nothing) unless a
                                                      copy is due, so it retries hourly from 02:00 UTC until the day's copy succeeds
    python scripts/evidence_backup.py --unpack state  after a restore from the copy: turns each compressed file back into the original

Safeguards (2026-11-18):
  - A file over 50 MB, even compressed, is not copied and the run counts as FAILED (it used to be one printed line in a log nobody reads).
  - The push is REFUSED when the copy would hold more than 20 % fewer files than the last pushed copy (its manifest.json): an empty or
    half-restored state/ on a new PC would otherwise mirror its deletions onto the only copy. To accept a real drop, create the file
    state/app/BACKUP_FORCE (empty is fine); it is used once and removed after the next successful push.
  - On a PC handed over to a server (state/HANDED_OVER.json, deploy/pc_handover.ps1) the push is refused the same way: the server's copy
    is the live one, and this PC's older state would overwrite it.

Status contract: state/app/backup_status.json, written atomically after every --push attempt (not by a dry run, and not when --if-due
finds nothing due). Readers (apex/hl_status.py, the Control Center) may rely on these keys:
    ok          bool        true only if the copy was pushed with nothing skipped and nothing refused
    at          str         ISO-8601 UTC time of this attempt, e.g. "2026-11-18T02:00:41+00:00"
    day         str         the UTC day of this attempt, "YYYY-MM-DD"
    files       int         files in the planned copy
    skipped     list        [{"path": "state/...", "mb": 61.2}] files over 50 MB even compressed, left out; non-empty means ok is false
    refused     str | null  why the push was refused (a drop in file count, a handed-over PC), else null
    error       str | null  what failed (skipped files, git, the push), else null; never holds the remote's address
    last_ok_at  str | null  "at" of the most recent attempt with ok true, carried over from attempt to attempt
    baseline    int | null  the file count of the last pushed manifest the drop was measured against
Suggested alerts: ok is false; or last_ok_at is missing or older than 26 hours (a day's copy and its retries all missed).
Exit status: 0 for a successful push, a dry run or nothing due; 1 for anything else.
"""
from __future__ import annotations

import argparse
import filecmp
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
DEST = Path(os.environ.get("APEX_EVIDENCE_DIR") or (r"C:\Users\User\apex-evidence" if os.name == "nt" else str(Path.home() / "apex-evidence")))
BRANCH = "evidence"
MAX_BYTES = 50 * 2**20
MAX_DROP = 0.20                       # a copy with more than this share fewer files than the last pushed one is refused
DUE_HOUR_UTC = 2                      # the day's first try; then once an hour until one succeeds
RETRY_S = 3600 - 300                  # keepalive looks every 15 minutes, so "an hour after the last try" lands on the 4th look
LOCK_STALE_S = 3 * 3600
MANIFEST = "manifest.json"            # in DEST, committed with each copy: what the drop check compares against
SKIP_DIRS = ("locks",)
SKIP_SUFFIXES = (".ps1", ".env", ".key", ".pem", ".lock", ".pid", ".part", ".tmp")
# Until 2026-11-18 only the end of a name was looked at, so a copy such as run.ps1.bak or mainnet.env.old (a key in it) went into the
# backup. These are refused wherever they stand in the name.
SKIP_INFIX = ("run.ps1", ".env")
# The Control Center's own credentials, which are state but not evidence: the owner token that authorises every control (halt, flatten,
# arm), the team's view-only links, the remote-access host and the private alert topic. Until 2026-11-18 nothing excluded them and the
# copy of 2026-11-17 committed the first three (security review). A copy is not a place for anything that opens a door.
# This script's own status and force flag are left out too: the status changes on every try and would make every copy a commit.
SKIP_FILES = ("app/token", "app/viewers.json", "app/remote.json", "app/alerts.json", "app/backup_status.json", "app/backup_force")
# The handover's list is state/app/token*: the token and any copy of it (token.bak, token.old) by its start, in app/ only.
SKIP_PREFIXES = ("app/token",)
PACKED = ".evidence.gz"               # a file over MAX_BYTES is stored as <name>.evidence.gz: a name no recorder uses, so a restore finds it alone


def state_dir() -> Path:
    return ROOT / "state"


def status_path() -> Path:
    return state_dir() / "app" / "backup_status.json"


def force_path() -> Path:
    return state_dir() / "app" / "BACKUP_FORCE"


def handover_path() -> Path:
    return state_dir() / "HANDED_OVER.json"


def lock_path() -> Path:
    return state_dir() / "locks" / "evidence_backup.lock"


def wanted(rel: Path) -> bool:
    top = rel.parts[0]
    if top.startswith("testnet") or top in SKIP_DIRS or top.endswith("_before_compact"):
        return False
    # Until 2026-11-21 any "testnet" in the path was refused too, which left the runners' testnet records (the only record of real fills)
    # on this PC alone (audit Y08). Their folders hold no key; the launcher with the key is state/testnet/run.ps1, refused above and below.
    name = rel.name.lower()
    low = rel.as_posix().lower()
    if low in SKIP_FILES or low.startswith(SKIP_PREFIXES):   # exact files and app/token*: a word match would also drop evidence such as the token-unlock books
        return False
    if any(w in name for w in SKIP_INFIX) or name.endswith((".key", ".pem")):     # run.ps1.bak, mainnet.env.old, .env.local: anywhere in the name
        return False
    return not (name.endswith(SKIP_SUFFIXES) or name.startswith(".env") or "secret" in name)


def plan(src: Optional[Path] = None):
    """(files to copy as (relative path, size), skipped for size as (relative path, size))."""
    src = state_dir() if src is None else src
    keep, big = [], []
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        if not wanted(rel):
            continue
        size = p.stat().st_size
        (big if size > MAX_BYTES else keep).append((rel, size))
    return keep, big


def pack(big, src: Optional[Path] = None, work: Optional[Path] = None):
    """Compress each file over MAX_BYTES into work as <name>.evidence.gz (no name or time in the header, so the same file gives the same bytes and
    an unchanged file is an unchanged commit). Returns (packed as (relative .gz path, size, the .gz file), still too big)."""
    src = state_dir() if src is None else src
    work = Path(tempfile.mkdtemp(prefix="apex_pack_")) if work is None else work
    packed, left = [], []
    for rel, size in big:
        out_rel = rel.with_name(rel.name + PACKED)
        if (src / out_rel).exists():                    # a real file of that name: storing ours there would overwrite it in the copy
            left.append((rel, size))
            continue
        out = work / out_rel
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(src / rel, "rb") as fi, open(out, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as fo:
            shutil.copyfileobj(fi, fo, 2**20)
        gz = out.stat().st_size
        if gz > MAX_BYTES:
            out.unlink()
            left.append((rel, size))
        else:
            packed.append((out_rel, gz, out))
    return packed, left


def unpack(folder: Path) -> list:
    """After a restore: every <name>.evidence.gz under the state folder is written back as <name> and removed. It needs no manifest, so
    it works on a state folder copied out of the evidence checkout on its own. Returns the files restored (relative to folder)."""
    folder = Path(folder)
    done = []
    for gz in sorted(folder.rglob("*" + PACKED)):
        out = gz.with_name(gz.name[:-len(PACKED)])
        tmp = out.with_name(out.name + ".unpack.tmp")
        with gzip.open(gz, "rb") as fi, open(tmp, "wb") as fo:
            shutil.copyfileobj(fi, fo, 2**20)
        os.replace(tmp, out)
        gz.unlink()
        done.append(out.relative_to(folder).as_posix())
    return done


GIT_TIMEOUT_S = 600
# Run by a scheduled task with nobody at the screen: a credential prompt would wait for ever, holding the lock and every later try.
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}


NETWORK = ("push", "fetch", "ls-remote", "clone", "pull")
# A transfer slower than 1 kB/s for a minute is given up (git's own setting), well before the timeout below.
SLOW = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60")


def _kill_tree(p: subprocess.Popen) -> None:
    """git push starts helpers (git-remote-https, the credential manager); killing git alone left them holding the pipes on Windows."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, timeout=60)
    else:
        p.kill()


def git(*args, cwd=None, check=True):
    cmd = ["git", *(SLOW if args and args[0] in NETWORK else ()), *args]
    p = subprocess.Popen(cmd, cwd=DEST if cwd is None else cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                         text=True, encoding="utf-8", errors="replace", env={**os.environ, **GIT_ENV})
    try:
        out, err = p.communicate(timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        raise subprocess.TimeoutExpired(cmd, GIT_TIMEOUT_S) from None
    r = subprocess.CompletedProcess(cmd, p.returncode, out, err)
    if check and r.returncode:
        raise subprocess.CalledProcessError(r.returncode, cmd, out, err)
    return r


def origin_url() -> str:
    return os.environ.get("APEX_EVIDENCE_REMOTE") or git("remote", "get-url", "origin", cwd=ROOT).stdout.strip()


def ensure_repo():
    if not (DEST / ".git").exists():
        DEST.mkdir(parents=True, exist_ok=True)
        git("init", "-b", BRANCH)
        git("remote", "add", "origin", origin_url())
        if git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, check=False).returncode == 0:
            git("fetch", "origin", BRANCH)
            git("reset", "--hard", f"origin/{BRANCH}")      # brings the last pushed manifest, so a new PC is checked against it
        (DEST / "README.md").write_text(
            "# APEX forward evidence\n\nData only: a daily copy of the trading checkout's git-ignored `state/` folder, made by\n"
            "`scripts/evidence_backup.py`. No code, no testnet launcher, no keys. A file over 50 MB is stored as <name>.evidence.gz:\n"
            "run `python scripts/evidence_backup.py --unpack <this folder>/state` first. Verify the ledger with\n"
            "`python -m apex.fund.ledger_verify <this folder>/state/ledger --online` from the code branch.\n", encoding="utf-8")
    elif git("remote", "get-url", "origin").stdout.strip() != origin_url():
        raise SystemExit(f"{DEST} has a different origin than the trading checkout; refusing")


def baseline() -> Optional[int]:
    """Files in the last copy: its manifest, or (a copy made before manifests) the files under DEST/state. None without a copy."""
    try:
        n = json.loads((DEST / MANIFEST).read_text(encoding="utf-8")).get("files")
        if isinstance(n, int) and n >= 0:
            return n
    except (OSError, ValueError, AttributeError):
        pass
    d = DEST / "state"
    if d.is_dir():
        return sum(1 for p in d.rglob("*") if p.is_file())
    return None


def refusal(files: int, base: Optional[int], forced: bool, handed_over: bool = False) -> Optional[str]:
    """Why this copy must not be pushed, or None. FORCE overrides either reason once."""
    if forced:
        return None
    if handed_over:
        return ("this PC was handed over to the server (state/HANDED_OVER.json): the server's copy is the live one and this PC's would "
                "overwrite it. Create state/app/BACKUP_FORCE to push anyway")
    if base and files < base * (1 - MAX_DROP):
        return (f"the copy would hold {files} files against {base} in the last pushed copy, a drop of {1 - files / base:.0%} (over "
                f"{MAX_DROP:.0%}). If state/ is empty or half restored, restore it first (docs/RUNBOOK.md). If the drop is real, create "
                "state/app/BACKUP_FORCE and run again")
    return None


def sync(keep, packed=()) -> int:
    """Mirror the planned files (and the compressed ones, from pack) into DEST/state; returns how many changed. Files no longer planned
    are removed."""
    dst_root = DEST / "state"
    changed = 0
    planned = {rel for rel, _ in keep} | {rel for rel, _, _ in packed}
    for rel, s in [(rel, state_dir() / rel) for rel, _ in keep] + [(rel, f) for rel, _, f in packed]:
        d = dst_root / rel
        if d.exists() and filecmp.cmp(s, d, shallow=False):
            continue
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        changed += 1
    if dst_root.exists():
        for d in sorted(dst_root.rglob("*"), reverse=True):
            if d.is_file() and d.relative_to(dst_root) not in planned:
                d.unlink()
                changed += 1
            elif d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    return changed


def write_manifest(files: int, total: int, stamp: str, compressed=()) -> None:
    """Rewritten only when the count, size or compressed list changed, so an unchanged state/ stays an unchanged commit. compressed: the
    state/-relative paths stored as <path>.evidence.gz (the key is left out when there are none, as before)."""
    p = DEST / MANIFEST
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    comp = sorted(compressed)
    if isinstance(old, dict) and old.get("files") == files and old.get("bytes") == total and (old.get("compressed") or []) == comp:
        return
    rec = {"files": files, "bytes": total, "at": stamp, **({"compressed": comp} if comp else {})}
    p.write_text(json.dumps(rec, indent=1) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------------------------------ status and scheduling
def read_status() -> dict:
    try:
        s = json.loads(status_path().read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(rec: dict) -> dict:
    p = status_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    return rec


def _parse(at) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def due(status: dict, now: datetime) -> bool:
    """From 02:00 UTC: due until an attempt of today has succeeded, at most once an hour."""
    now = now.astimezone(timezone.utc)
    if now.hour < DUE_HOUR_UTC:
        return False
    today = now.strftime("%Y-%m-%d")
    last = _parse(status.get("at"))
    if last is None:
        return True
    if status.get("ok") is True and status.get("day") == today:
        return False
    return (now - last).total_seconds() >= RETRY_S


def take_lock() -> bool:
    p = lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {datetime.now(timezone.utc).isoformat(timespec='seconds')}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - p.stat().st_mtime > LOCK_STALE_S:
                    p.unlink()
                    continue
            except OSError:
                continue
            return False
    return False


def _verb(cmd) -> list:
    """git's subcommand and its first argument, past any -c settings."""
    parts = [str(c) for c in cmd[1:]]
    while len(parts) >= 2 and parts[0] == "-c":
        parts = parts[2:]
    return parts[:2]


def _clean(text: str) -> str:
    """git's own message, without any URL (the remote's address can carry a token)."""
    return re.sub(r"\S+://\S+", "<remote>", text or "").strip()[:300]


def push(now: Optional[datetime] = None) -> dict:
    """One attempt: plan, check, copy, commit, push. Always returns (and writes) the status record."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    prev = read_status()
    rec = {"ok": False, "at": now.isoformat(timespec="seconds"), "day": now.strftime("%Y-%m-%d"), "files": 0, "skipped": [],
           "refused": None, "error": None, "last_ok_at": prev.get("last_ok_at"), "baseline": None}
    work = Path(tempfile.mkdtemp(prefix="apex_pack_"))
    try:
        keep, big = plan()
        packed, big = pack(big, work=work)
        total = sum(s for _, s in keep) + sum(s for _, s, _ in packed)
        rec["files"] = len(keep) + len(packed)
        rec["skipped"] = [{"path": f"state/{rel.as_posix()}", "mb": round(size / 2**20, 1)} for rel, size in big]
        print(f"{rec['files']} files, {total / 2**20:.1f} MB to {DEST} (branch {BRANCH})")
        for rel, size, _ in packed:
            print(f"  over 50 MB, copied compressed: state/{rel.as_posix()} ({size / 2**20:.1f} MB)")
        for rel, size in big:
            print(f"  not copied, over 50 MB even compressed: state/{rel.as_posix()} ({size / 2**20:.0f} MB)")
        ensure_repo()
        rec["baseline"] = base = baseline()
        forced = force_path().exists()
        why = refusal(rec["files"], base, forced, handover_path().exists())
        if why:
            rec["refused"] = why
            print("REFUSED, nothing was copied or pushed:", why)
            return write_status(rec)
        if forced:
            print("BACKUP_FORCE is present: the file-count check is skipped for this copy")
        changed = sync(keep, packed)
        stamp = now.strftime("%Y-%m-%dT%H:%MZ")
        write_manifest(rec["files"], total, stamp, [rel.with_name(rel.name[:-len(PACKED)]).as_posix() for rel, _, _ in packed])
        git("add", "-A", ".")                              # this repository holds only the copy, never the trading checkout
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            print("Nothing changed since the last copy.")
        else:
            head = git("rev-parse", "--short", "HEAD", cwd=ROOT, check=False).stdout.strip() or "unknown"
            git("-c", "user.name=APEX evidence", "-c", "user.email=evidence@apex.invalid", "commit", "-q", "-m",
                f"Evidence copy {stamp}: {changed} files changed (code {head})")
            print(f"Committed {changed} changed files.")
        r = git("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", check=False)   # never forced: a diverged branch fails loudly
        if r.returncode != 0:
            rec["error"] = "push failed: " + _clean(r.stderr)
            print("push failed:", _clean(r.stderr), file=sys.stderr)
            return write_status(rec)
        print(f"Pushed to origin {BRANCH}.")
        if forced:
            force_path().unlink(missing_ok=True)
        if big:
            rec["error"] = f"{len(big)} file(s) over 50 MB even compressed were not copied: " + ", ".join(s["path"] for s in rec["skipped"][:5])
            print("FAILED:", rec["error"])
            return write_status(rec)
        rec["ok"] = True
        rec["last_ok_at"] = rec["at"]
        return write_status(rec)
    except SystemExit as e:
        rec["error"] = str(e)[:300]
    except subprocess.CalledProcessError as e:
        rec["error"] = f"git {' '.join(_verb(e.cmd))} failed: {_clean(e.stderr)}"
    except subprocess.TimeoutExpired as e:
        rec["error"] = f"git {' '.join(_verb(e.cmd))} gave no answer in {GIT_TIMEOUT_S} s (a network or sign-in problem)"
    except Exception as e:                                  # anything else is still a failed attempt the status must show
        rec["error"] = f"{type(e).__name__}: {_clean(str(e))}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("FAILED:", rec["error"], file=sys.stderr)
    return write_status(rec)


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--push", action="store_true", help="copy, commit and push; without it, only report")
    a.add_argument("--if-due", action="store_true", help="with --push: only when today's copy has not yet succeeded, at most hourly")
    a.add_argument("--unpack", metavar="STATE", help="after a restore: decompress the files the copy stored compressed, in this state folder")
    x = a.parse_args(argv)
    if x.unpack:
        done = unpack(Path(x.unpack))
        print(f"{len(done)} compressed file(s) restored" + (": " + ", ".join(done) if done else ""))
        return 0
    if not x.push:
        keep, big = plan()
        total = sum(s for _, s in keep)
        print(f"{len(keep)} files, {total / 2**20:.1f} MB to {DEST} (branch {BRANCH} of origin)")
        for rel, size in big:
            print(f"  over 50 MB: state/{rel.as_posix()} ({size / 2**20:.0f} MB), copied gzip-compressed if that is under 50 MB")
        print("Dry run. Pass --push to copy, commit and push.")
        return 0
    now = datetime.now(timezone.utc)
    if x.if_due and not due(read_status(), now):
        return 0                                           # silent: keepalive appends this output to the day's log every 15 minutes
    if not take_lock():
        if not x.if_due:
            print("another evidence copy is running; try again later")
        return 0 if x.if_due else 1
    try:
        print(f"--- {now.isoformat(timespec='seconds')} evidence copy")
        rec = push(now)
    finally:
        lock_path().unlink(missing_ok=True)
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
