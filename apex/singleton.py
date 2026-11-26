"""One copy of each long-running loop, whichever Windows session started it.

The keepalive script used to find a loop by reading process command lines. A process started by an S4U scheduled task
shows no command line to an interactive session (2026-11-12), and the other way round, so a keepalive running in one
session could not see a loop started in the other and would start a second copy. Each loop now holds an operating-system
lock on state/locks/<name>.lock for its whole life. The lock goes with the process, so a killed loop leaves nothing to
clear, and a second copy that cannot take it exits at once.

    python -m apex.singleton held <name>     exit 0 if a running loop holds the lock, 1 if it is free, 2 if that could not be
                                             established (bad arguments, or any error: the reason is on stderr). It also prints
                                             one word, held or free, so a caller can tell a real answer from a crashed interpreter
                                             (Python itself exits 1 on an uncaught error, which read as "free" until 2026-11-18).
"""
from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Optional

try:
    from .compact import _try_lock, _unlock
except BaseException as _e:                                   # run as the keepalive's probe, a failed import must not exit 1 ("free")
    if __name__ == "__main__":
        print(f"apex.singleton: could not load the lock code: {type(_e).__name__}", file=sys.stderr)
        sys.exit(2)
    raise

ROOT = Path(__file__).resolve().parents[1]
# "mainnet" was missing until 2026-11-17, so `python -m apex.live.mainnet --loop` raised "unknown loop 'mainnet'" at its first line and
# the armed loop could not have started (found by two builders; tests/test_singleton.py now checks every literal against this list).
# quiet_alert and fullrate take the same lock at the same path themselves (their own hold()), so listing them is what lets
# `python -m apex.singleton held <name>`, and so the keepalive script, see them.
NAMES = ("stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record", "mainnet", "quiet_alert", "fullrate", "twin_exec", "master_all_stacks", "carry_book")
# A loop that keeps its lock in its own state folder: the twin executor's is one per state folder (twin_exec.hold_lock), and a second
# lock beside it would be a second thing to get wrong. The name reads that same file.
ELSEWHERE = {"twin_exec": Path("state") / "twin_exec" / "loop.lock"}


class SharedRootError(RuntimeError):
    """The checkout says it is a linked git worktree but its main checkout cannot be found: no lock is safe to take."""


def shared_root(root: Optional[Path] = None) -> Path:
    """The checkout whose state/ every copy of the code shares: ROOT itself, or the main checkout when ROOT is a linked git worktree.

    Each worktree used to take its own state/locks (audit 2026-11-26), so a testnet or mainnet loop started from a worktree held a
    different lock from production and could trade the same account beside it. A worktree's .git is a file, "gitdir: <main>/.git/
    worktrees/<wt>", and that folder's commondir names <main>/.git. ROOT/.git a folder, or no .git at all (a test's tmp_path), is
    ROOT unchanged. A .git file that cannot be read or does not lead to a main checkout raises SharedRootError: never a lonely lock."""
    base = Path(root if root is not None else ROOT)
    dotgit = base / ".git"
    if dotgit.is_dir() or not (dotgit.exists() or dotgit.is_symlink()):
        return base
    try:
        line = dotgit.read_text(encoding="utf-8").strip()
        if not line.startswith("gitdir:") or not line[7:].strip():
            raise SharedRootError(f"{dotgit} does not name a gitdir")
        gitdir = Path(line[7:].strip())
        gitdir = (gitdir if gitdir.is_absolute() else base / gitdir).resolve(strict=True)
        common_file = gitdir / "commondir"
        if common_file.is_file():
            common = Path(common_file.read_text(encoding="utf-8").strip())
            common = (common if common.is_absolute() else gitdir / common).resolve(strict=True)
        elif gitdir.parent.name == "worktrees":
            common = gitdir.parent.parent.resolve(strict=True)
        else:
            raise SharedRootError(f"{gitdir} is not a linked worktree's gitdir (a submodule or a broken checkout)")
    except SharedRootError:
        raise
    except (OSError, UnicodeError, ValueError) as e:
        raise SharedRootError(f"cannot follow {dotgit} to the main checkout: {type(e).__name__}: {e}") from e
    main = common.parent
    if common.name != ".git" or not common.is_dir() or (main / ".git").resolve() != common:
        raise SharedRootError(f"{dotgit} leads to {common}, which is not the .git folder of a main checkout (a bare repository?)")
    return main


def _path(name: str, root: Optional[Path] = None) -> Path:
    """An explicit root is used as given; the default is shared_root(), the same file from every worktree of this repository."""
    if name not in NAMES:
        raise ValueError(f"unknown loop {name!r}; expected one of {', '.join(NAMES)}")
    base = Path(root) if root is not None else shared_root()
    if name in ELSEWHERE:
        path = base / ELSEWHERE[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    folder = base / "state" / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{name}.lock"


class Held:
    """The lock while this process lives. Keep a reference to it; release() is for tests and orderly exits."""

    def __init__(self, fd: int, path: Path):
        self.fd, self.path = fd, path

    def release(self) -> None:
        if self.fd is None:
            return
        with contextlib.suppress(OSError):
            _unlock(self.fd)
        os.close(self.fd)
        self.fd = None


def _take(name: str, root: Optional[Path] = None) -> Optional[Held]:
    path = _path(name, root)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        _try_lock(fd)
    except OSError:
        os.close(fd)
        return None
    return Held(fd, path)


def hold(name: str, root: Optional[Path] = None) -> Optional[Held]:
    """The lock for `name`, or None when another copy holds it."""
    h = _take(name, root)
    if h is not None:
        with contextlib.suppress(OSError):                # informational only: who holds it
            (h.path.parent / f"{name}.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    return h


def held(name: str, root: Optional[Path] = None) -> bool:
    """True when some process holds the lock for `name`. Taking and dropping a free lock changes nothing."""
    h = _take(name, root)
    if h is None:
        return True
    h.release()
    return False


def hold_or_exit(name: str) -> Held:
    """For a loop's start: the lock, or exit code 3 with a line saying another copy runs."""
    h = hold(name)
    if h is None:
        print(f"another copy of {name} is running (it holds {_path(name)}); this one exits", flush=True)
        raise SystemExit(3)
    return h


HELD, FREE, UNKNOWN = 0, 1, 2


def main(argv=None) -> int:
    """0 held, 1 free, 2 unknown. Nothing but a completed look at the lock may answer 0 or 1: the keepalive script starts a loop on 1."""
    try:
        a = (argv if argv is not None else sys.argv[1:])
        if len(a) != 2 or a[0] != "held" or a[1] not in NAMES:
            print(f"usage: python -m apex.singleton held <{'|'.join(NAMES)}>", file=sys.stderr)
            return UNKNOWN
        is_held = held(a[1])
    except BaseException as e:                                # KeyboardInterrupt and SystemExit too: an interrupted look is not "free"
        with contextlib.suppress(Exception):
            print(f"apex.singleton: could not read the lock: {type(e).__name__}: {str(e)[:300]}", file=sys.stderr)
        return UNKNOWN
    with contextlib.suppress(Exception):                      # a closed stdout must not turn the answer into a crash
        print("held" if is_held else "free", flush=True)
    return HELD if is_held else FREE


if __name__ == "__main__":
    try:
        _code = main()
    except BaseException:                                     # main() already catches; this is the belt to its braces
        _code = UNKNOWN
    try:                                                      # python flushes stdout at exit and exits 120 if that fails; never 1 either way
        sys.stdout.flush()
    except Exception:
        pass
    sys.exit(_code)
