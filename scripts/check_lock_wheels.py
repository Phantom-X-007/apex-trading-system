"""Does every version in requirements.lock exist as a ready-made wheel for the machines APEX installs on? Needs the internet.

    python scripts/check_lock_wheels.py                    the PC (win_amd64, CPython 3.13) and the server image (manylinux x86_64)
    python scripts/check_lock_wheels.py --target pc        one of them

Run it before shipping a new requirements.lock (after `scripts/make_lock.py --write`): the lock is made in a Linux environment without
network, where a Windows wheel cannot be seen. For each target it asks pip to download every pinned package, wheels only, for that
platform and Python, without installing anything (`pip download --only-binary :all: --no-deps --platform ... --python-version 3.13`),
into a temporary folder that is removed afterwards. One package at a time, so a missing one is named rather than stopping the rest.
Exit 1 and a list when any is missing. pip comes from this interpreter or, failing that, the first `pip` on PATH.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements.lock"
TARGETS: Dict[str, List[str]] = {
    "pc": ["--platform", "win_amd64"],
    "server": ["--platform", "manylinux2014_x86_64", "--platform", "manylinux_2_17_x86_64", "--platform", "manylinux_2_28_x86_64"],
}
PYTHON = "3.13"


def pins(path: Path = LOCK) -> List[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and "==" in line:
            out.append(line.split(";")[0].strip())
    return out


def pip_command() -> List[str]:
    if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode == 0:
        return [sys.executable, "-m", "pip"]
    found = shutil.which("pip") or shutil.which("pip3")
    if not found:
        raise SystemExit("pip was not found: run this with a Python that has pip")
    return [found]


def command(pip: List[str], pin: str, target: str, dest: str) -> List[str]:
    return [*pip, "download", "--quiet", "--no-deps", "--only-binary", ":all:", *TARGETS[target], "--python-version", PYTHON,
            "--implementation", "cp", "--dest", dest, pin]


def missing(target: str, pinned: List[str], run: Callable = subprocess.run, pip: List[str] = None) -> List[str]:
    pip = pip or pip_command()
    out = []
    with tempfile.TemporaryDirectory() as dest:
        for pin in pinned:
            r = run(command(pip, pin, target, dest), capture_output=True, text=True)
            if r.returncode != 0:
                out.append(pin)
    return out


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--target", choices=sorted(TARGETS), action="append")
    x = a.parse_args(argv)
    pinned = pins()
    bad = 0
    for target in x.target or sorted(TARGETS):
        gone = missing(target, pinned)
        bad += len(gone)
        print(f"{target}: {len(pinned) - len(gone)} of {len(pinned)} pinned packages have a wheel for Python {PYTHON}")
        for pin in gone:
            print(f"  NO WHEEL: {pin}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
