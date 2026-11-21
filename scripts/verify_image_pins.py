"""Offline production image & lockfile hygiene verifier (Audit Y15).

Checks without network access:
  1. Every requirement in `deploy/requirements.txt` is unversioned (versions live only in
     `requirements.lock` to prevent dual-pin drift) and has an exact `==` pin in `requirements.lock`.
  2. Zero `pytest` / `pytest-*` or dev/test-only tooling is present in `deploy/requirements.txt`.
  3. Every non-comment entry in `requirements.lock` is an exact `==` pin (with no duplicate packages).
  4. `deploy/Dockerfile` enforces `--only-binary :all:`, `-c requirements.lock`, copies both
     `deploy/requirements.txt` and `requirements.lock` before `pip install`, does not copy `tests/`,
     and drops privileges to non-root `USER apex`.

Usage:
    python scripts/verify_image_pins.py
    python scripts/verify_image_pins.py --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]

# Dev/test-only packages that must never ship in the production server Docker image.
FORBIDDEN_PROD_PACKAGES = frozenset({
    "pytest",
    "coverage",
    "mypy",
    "ruff",
    "flake8",
    "black",
    "isort",
    "tox",
    "nox",
    "hypothesis",
    "faker",
    "freezegun",
    "responses",
    "pdbpp",
    "ipdb",
    "ipython",
    "jupyter",
    "notebook",
    "pre-commit",
})
FORBIDDEN_PROD_PREFIXES: Tuple[str, ...] = ("pytest-",)

_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.\-]*)")
_PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.\-]*)==([^\s;\\]+)")


def canonicalize(name: str) -> str:
    """PEP 503 canonical distribution name."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def is_forbidden_prod_package(canon_name: str) -> bool:
    return canon_name in FORBIDDEN_PROD_PACKAGES or any(canon_name.startswith(p) for p in FORBIDDEN_PROD_PREFIXES)


def parse_requirements(path: Path) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Return `([(canonical_name, raw_name), ...], errors)` for `deploy/requirements.txt`."""
    errors: List[str] = []
    if not path.exists():
        return [], [f"missing requirements file: {path}"]
    reqs: List[Tuple[str, str]] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            errors.append(f"{path.name}:{lineno}: unexpected pip option in production requirements: {line!r}")
            continue
        if any(ch in line for ch in "=<>~@") or "://" in line:
            errors.append(f"{path.name}:{lineno}: version/URL specifier belongs in requirements.lock, not {path.name}: {line!r}")
        m = _NAME_RE.match(line)
        if not m:
            errors.append(f"{path.name}:{lineno}: cannot parse package name from {line!r}")
            continue
        pkg = m.group(1)
        canon = canonicalize(pkg)
        if canon in seen:
            errors.append(f"{path.name}:{lineno}: duplicate requirement {pkg!r}")
            continue
        seen.add(canon)
        if is_forbidden_prod_package(canon):
            errors.append(f"{path.name}:{lineno}: dev/test-only package must not be in production requirements: {pkg!r}")
        reqs.append((canon, pkg))
    if not reqs:
        errors.append(f"{path.name}: contains zero production requirements")
    return reqs, errors


def parse_lockfile(path: Path) -> Tuple[Dict[str, str], List[str]]:
    """Return `({canonical_name: version}, errors)` for `requirements.lock`."""
    errors: List[str] = []
    if not path.exists():
        return {}, [f"missing lockfile: {path}"]
    pins: Dict[str, str] = {}
    in_hash_continuation = False
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            in_hash_continuation = False
            continue
        if in_hash_continuation:
            if not line.startswith("--hash="):
                errors.append(f"{path.name}:{lineno}: expected --hash= continuation line, got {line!r}")
            in_hash_continuation = line.endswith("\\")
            continue
        m = _PIN_RE.match(line)
        if not m:
            errors.append(f"{path.name}:{lineno}: lockfile entry is not an exact == pin: {line!r}")
            continue
        canon = canonicalize(m.group(1))
        version = m.group(2)
        if canon in pins:
            errors.append(f"{path.name}:{lineno}: duplicate lockfile pin for {m.group(1)!r}")
            continue
        pins[canon] = version
        in_hash_continuation = line.endswith("\\")
    if not pins:
        errors.append(f"{path.name}: contains zero pinned packages")
    return pins, errors


def check_dockerfile(path: Path) -> List[str]:
    """Verify `deploy/Dockerfile` enforces wheel-only locked install and non-root `USER apex`."""
    errors: List[str] = []
    if not path.exists():
        return [f"missing Dockerfile: {path}"]
    lines = path.read_text(encoding="utf-8").splitlines()
    # Join backslash-continued instructions for reliable inspection.
    instructions: List[str] = []
    buf = ""
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            instructions.append((buf + stripped).strip())
            buf = ""
    if buf.strip():
        instructions.append(buf.strip())

    pip_idx: Optional[int] = None
    copy_lock_idx: Optional[int] = None
    copy_req_idx: Optional[int] = None
    users: List[str] = []
    for idx, inst in enumerate(instructions):
        upper = inst.upper()
        if upper.startswith("COPY ") or upper.startswith("ADD "):
            if "requirements.lock" in inst and copy_lock_idx is None:
                copy_lock_idx = idx
            if "requirements.txt" in inst and copy_req_idx is None:
                copy_req_idx = idx
            if re.search(r"(^|\s)(\./)?tests(\s|/|$)", inst):
                errors.append(f"{path.name}: production image must not copy tests/: {inst!r}")
        if upper.startswith("RUN ") and re.search(r"\bpip3?\s+install\b", inst):
            if pip_idx is None:
                pip_idx = idx
            if not re.search(r"--only-binary(?:=|\s+):all:", inst):
                errors.append(f"{path.name}: pip install must enforce --only-binary :all:")
            if not re.search(r"(?:-c|--constraint)(?:=|\s+)requirements\.lock\b", inst):
                errors.append(f"{path.name}: pip install must enforce -c requirements.lock")
            if not re.search(r"(?:-r|--requirement)(?:=|\s+)(?:deploy/)?requirements\.txt\b", inst):
                errors.append(f"{path.name}: pip install must install from -r requirements.txt")
        if upper.startswith("USER "):
            parts = inst.split()
            if len(parts) >= 2:
                users.append(parts[1])

    if pip_idx is None:
        errors.append(f"{path.name}: missing RUN pip install instruction")
    else:
        if copy_req_idx is None or copy_req_idx > pip_idx:
            errors.append(f"{path.name}: deploy/requirements.txt must be copied before RUN pip install")
        if copy_lock_idx is None or copy_lock_idx > pip_idx:
            errors.append(f"{path.name}: requirements.lock must be copied before RUN pip install")

    if not users or users[-1] != "apex":
        errors.append(f"{path.name}: final USER directive must be non-root 'USER apex' (found: {users[-1] if users else 'none'})")
    return errors


def verify(
    root: Path = ROOT,
    *,
    requirements: Optional[Path] = None,
    lockfile: Optional[Path] = None,
    dockerfile: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run all offline Y15 image/lockfile hygiene checks and return a structured report."""
    root = Path(root)
    req_path = Path(requirements) if requirements is not None else root / "deploy" / "requirements.txt"
    lock_path = Path(lockfile) if lockfile is not None else root / "requirements.lock"
    docker_path = Path(dockerfile) if dockerfile is not None else root / "deploy" / "Dockerfile"

    reqs, req_errors = parse_requirements(req_path)
    pins, lock_errors = parse_lockfile(lock_path)
    docker_errors = check_dockerfile(docker_path)

    pin_errors: List[str] = []
    for canon, raw_name in reqs:
        if canon not in pins:
            pin_errors.append(f"unpinned production requirement: {raw_name!r} has no exact == pin in {lock_path.name}")

    errors = req_errors + lock_errors + pin_errors + docker_errors
    return {
        "ok": len(errors) == 0,
        "checked_requirements": len(reqs),
        "locked_packages": len(pins),
        "errors": errors,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Offline production Docker image & lockfile pin verifier (Audit Y15).")
    ap.add_argument("--root", type=Path, default=ROOT, help="Repository root directory.")
    ap.add_argument("--requirements", type=Path, default=None, help="Override path to deploy/requirements.txt.")
    ap.add_argument("--lock", type=Path, default=None, help="Override path to requirements.lock.")
    ap.add_argument("--dockerfile", type=Path, default=None, help="Override path to deploy/Dockerfile.")
    ap.add_argument("--json", action="store_true", help="Print structured JSON output.")
    args = ap.parse_args(argv)

    report = verify(args.root, requirements=args.requirements, lockfile=args.lock, dockerfile=args.dockerfile)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if report["ok"]:
            print(f"OK: {report['checked_requirements']} production requirement(s) pinned in {report['locked_packages']} lock entries; Dockerfile hygiene verified.")
        else:
            print(f"FAIL: {len(report['errors'])} image/lockfile hygiene violation(s):")
            for err in report["errors"]:
                print(f"  - {err}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
