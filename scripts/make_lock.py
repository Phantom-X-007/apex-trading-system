"""The pinned dependency list (requirements.lock) the tests passed with, and the check that an interpreter matches it.

    python scripts/make_lock.py --write     rewrite requirements.lock from THIS interpreter's installed packages (run it in the
                                            environment the full test suite just passed in; it needs no network and no pip)
    python scripts/make_lock.py --check     exit 1 and list the differences when this interpreter's packages are not the lock's

The lock holds the project's dependency closure only: pyproject's dependencies and its crypto, llm, ops and dev extras, plus the
server's deploy/requirements.txt, followed through each package's own requirements. Whatever else happens to be installed (an
editor's helpers, uvloop) is left out. Markers are evaluated for the platform it runs on (Linux); no package of the closure is
Linux-only (checked 2026-11-18), so the same file installs on the Windows PC, where pip adds what Windows alone needs (colorama, for
pytest) at its newest version.
The Dockerfile installs with `-c requirements.lock`; scripts/install_deps.ps1 ("APEX Install Packages.bat") installs it on the PC, wheels
only for the packages the `# binary-only:` line names (those with compiled code). This environment has no network, so whether every
pinned version has a wheel for the PC (win_amd64, CPython 3.13) and the image (manylinux x86_64) is NOT checked here: run
`python scripts/check_lock_wheels.py` on a machine with internet before shipping a new lock.
Optional groups not in the tested environment (mt5: Windows only; research: statsmodels) stay unpinned in pyproject.toml.
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
from importlib import metadata
from pathlib import Path

from packaging.markers import Marker, default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements.lock"
EXTRAS = ("crypto", "llm", "ops", "dev")
HEADER = ("# Pinned from the environment the full test suite passed in (scripts/make_lock.py --write). Do not edit by hand.\n"
          "# PC: double-click \"APEX Install Packages.bat\". Server image: deploy/Dockerfile installs with -c requirements.lock.\n")


def roots(root: Path = ROOT) -> list[Requirement]:
    py = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    out = [Requirement(r) for r in py.get("dependencies", [])]
    for extra in EXTRAS:
        out += [Requirement(r) for r in py.get("optional-dependencies", {}).get(extra, [])]
    for line in (root / "deploy" / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            out.append(Requirement(line))
    return out


def _applies(marker: Marker | None, extra: str = "") -> bool:
    if marker is None:
        return True
    return marker.evaluate({**default_environment(), "extra": extra})


def closure(reqs: list[Requirement]) -> dict[str, tuple[str, str]]:
    """{canonical name: (distribution name, version)} for every installed package the requirements reach on this platform."""
    seen: dict[str, tuple[str, str]] = {}
    todo = [(r, "") for r in reqs]
    while todo:
        req, extra = todo.pop()
        if not _applies(req.marker, extra):
            continue
        key = canonicalize_name(req.name)
        try:
            dist = metadata.distribution(req.name)
        except metadata.PackageNotFoundError:
            continue                                  # an optional group not installed here: it stays unpinned
        if key not in seen:
            seen[key] = (dist.metadata["Name"], dist.version)
            todo += [(Requirement(r), "") for r in (dist.requires or [])]
        for x in req.extras:                          # e.g. eth-hash[pycryptodome]: requirements guarded by `extra == "..."`
            todo += [(Requirement(r), x) for r in (dist.requires or []) if "extra" in str(Requirement(r).marker or "")]
    return seen


def compiled(pins: dict[str, tuple[str, str]]) -> list[str]:
    """The pinned packages installed from a platform wheel (compiled code). Built from source on a PC without
    a compiler they fail, or hang half-way, so the PC installer refuses anything but a ready-made wheel for these. A package counts
    when its wheel says Root-Is-Purelib false or carries any tag but *-none-any."""
    out = []
    for key, (name, _) in pins.items():
        try:
            wheel = metadata.distribution(name).read_text("WHEEL") or ""
        except metadata.PackageNotFoundError:
            continue
        tags = re.findall(r"^Tag:\s*(\S+)", wheel, re.M)
        if re.search(r"^Root-Is-Purelib:\s*false", wheel, re.I | re.M) or any(not t.endswith("-none-any") for t in tags):
            out.append(key)                       # coincurve says purelib yet ships .so files: its platform tag is what tells
    return sorted(out)


def render(pins: dict[str, tuple[str, str]]) -> str:
    return (HEADER + "# binary-only: " + ",".join(compiled(pins)) + "\n"
            + "".join(f"{name}=={version}\n" for name, version in sorted(pins.values(), key=lambda p: canonicalize_name(p[0]))))


def binary_only(path: Path = LOCK) -> list[str]:
    """The `# binary-only:` line of the lock, as written by render()."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# binary-only:"):
            return [x for x in line.split(":", 1)[1].strip().split(",") if x]
    return []


def read_lock(path: Path = LOCK) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)", line.strip())
        if m:
            out[canonicalize_name(m.group(1))] = m.group(2)
    return out


def differences(lock: dict[str, str]) -> list[str]:
    """What this interpreter has that the lock does not say: missing packages and other versions."""
    out = []
    for key, want in sorted(lock.items()):
        try:
            have = metadata.version(key)
        except metadata.PackageNotFoundError:
            out.append(f"{key}: not installed (lock {want})")
            continue
        if have != want:
            out.append(f"{key}: {have} installed, lock {want}")
    return out


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--write", action="store_true")
    g.add_argument("--check", action="store_true")
    x = a.parse_args(argv)
    if x.write:
        pins = closure(roots())
        LOCK.write_text(render(pins), encoding="utf-8")
        print(f"{LOCK.name}: {len(pins)} packages, Python {sys.version.split()[0]}")
        return 0
    diff = differences(read_lock())
    for d in diff:
        print(d)
    print("all packages match requirements.lock" if not diff else f"{len(diff)} package(s) differ from requirements.lock")
    return 1 if diff else 0


if __name__ == "__main__":
    raise SystemExit(main())
