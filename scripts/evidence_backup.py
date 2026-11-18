"""Copy the forward evidence off this PC: state/ (minus anything testnet, locks and compaction backups) to the `evidence`
branch of the project's own private GitHub repository.

Why: state/ is git-ignored, so the forward ledger, the paper journals and every forward recorder's output lived only on
this disk, on a PC with a CPU that logs corrected machine-check errors. The ledger's Bitcoin time-stamps prove when a
hash existed, not what the lines said; lose the disk and the record is gone.

It works in its own repository (default C:\\Users\\User\\apex-evidence), never in the trading checkout, and commits only
when something changed. The branch holds data only, no code. Nothing under state/testnet* is ever copied (the testnet
key's file and the account's fills live there), nor any *.ps1, .env, .key or .pem file, nor a file over 50 MB.

    python scripts/evidence_backup.py            dry run: what would be copied, and how much
    python scripts/evidence_backup.py --push     copy, commit and push to origin's `evidence` branch
"""
from __future__ import annotations

import argparse
import filecmp
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = Path(os.environ.get("APEX_EVIDENCE_DIR", r"C:\Users\User\apex-evidence"))
BRANCH = "evidence"
MAX_BYTES = 50 * 2**20
SKIP_DIRS = ("locks",)
SKIP_SUFFIXES = (".ps1", ".env", ".key", ".pem", ".lock", ".pid", ".part", ".tmp")
# The Control Center's own credentials, which are state but not evidence: the owner token that authorises every control (halt, flatten,
# arm), the team's view-only links, the remote-access host and the private alert topic. Until 2026-11-18 nothing excluded them and the
# copy of 2026-11-17 committed the first three (security review). A copy is not a place for anything that opens a door.
SKIP_FILES = ("app/token", "app/viewers.json", "app/remote.json", "app/alerts.json")


def wanted(rel: Path) -> bool:
    top = rel.parts[0]
    if top.startswith("testnet") or top in SKIP_DIRS or top.endswith("_before_compact"):
        return False
    if any("testnet" in p for p in rel.parts):          # e.g. state/hl_core_exec/stack_max/testnet: the account's own files
        return False
    name = rel.name.lower()
    if rel.as_posix().lower() in SKIP_FILES:            # these exact files and no pattern: a word match would also drop evidence such as the token-unlock books
        return False
    return not (name.endswith(SKIP_SUFFIXES) or name.startswith(".env") or "secret" in name)


def plan(src: Path = ROOT / "state"):
    """(files to copy as (relative path, size), skipped for size)."""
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


def git(*args, cwd=DEST, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True, encoding="utf-8")


def origin_url() -> str:
    return git("remote", "get-url", "origin", cwd=ROOT).stdout.strip()


def ensure_repo():
    if not (DEST / ".git").exists():
        DEST.mkdir(parents=True, exist_ok=True)
        git("init", "-b", BRANCH)
        git("remote", "add", "origin", origin_url())
        if git("ls-remote", "--exit-code", "--heads", "origin", BRANCH, check=False).returncode == 0:
            git("fetch", "origin", BRANCH)
            git("reset", "--hard", f"origin/{BRANCH}")
        (DEST / "README.md").write_text(
            "# APEX forward evidence\n\nData only: a daily copy of the trading checkout's git-ignored `state/` folder, made by\n"
            "`scripts/evidence_backup.py`. No code, no testnet account files, no keys. Verify the ledger with\n"
            "`python -m apex.fund.ledger_verify <this folder>/state/ledger --online` from the code branch.\n", encoding="utf-8")
    elif git("remote", "get-url", "origin").stdout.strip() != origin_url():
        raise SystemExit(f"{DEST} has a different origin than the trading checkout; refusing")


def sync(keep) -> int:
    """Mirror the planned files into DEST/state; returns how many changed. Files no longer planned are removed."""
    dst_root = DEST / "state"
    changed = 0
    planned = {rel for rel, _ in keep}
    for rel, _ in keep:
        s, d = ROOT / "state" / rel, dst_root / rel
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


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--push", action="store_true", help="copy, commit and push; without it, only report")
    x = a.parse_args(argv)
    keep, big = plan()
    total = sum(s for _, s in keep)
    print(f"{len(keep)} files, {total / 2**20:.1f} MB to {DEST} (branch {BRANCH} of origin)")
    for rel, size in big:
        print(f"  not copied, over 50 MB: state/{rel} ({size / 2**20:.0f} MB)")
    if not x.push:
        print("Dry run. Pass --push to copy, commit and push.")
        return 0
    ensure_repo()
    changed = sync(keep)
    git("add", "-A", ".")                                  # this repository holds only the copy, never the trading checkout
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("Nothing changed since the last copy.")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        head = git("rev-parse", "--short", "HEAD", cwd=ROOT).stdout.strip()
        git("-c", "user.name=APEX evidence", "-c", "user.email=evidence@apex.invalid", "commit", "-q", "-m",
            f"Evidence copy {stamp}: {changed} files changed (code {head})")
        print(f"Committed {changed} changed files.")
    r = git("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", check=False)   # never forced: a diverged branch fails loudly
    if r.returncode != 0:
        print("push failed:", r.stderr.strip()[:300], file=sys.stderr)
        return 1
    print(f"Pushed to origin {BRANCH}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
