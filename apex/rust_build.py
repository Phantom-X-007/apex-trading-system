"""Builds the Rust core (rust/apex-core) on this PC and installs it for this Python: the research job "rust_build".

python -m apex.rust_build       cargo build --release, maturin build --release, pip install of the wheel, then a check that the
                                Rust results equal the Python ones on a synthetic day. Writes reports/rust_build.json.

Why a job: the owner does not use a terminal, and the module is optional (apex/core_bridge.py runs the Python without it), so
building it is a step anyone can queue and nothing waits on. It needs the rustup toolchain (found on PATH or in ~/.cargo/bin) and,
on Windows with the usual MSVC toolchain, the Microsoft C++ build tools for the linker; a missing one is reported in plain words,
with what to install, and nothing else is changed. It sends no order and touches no state/ file.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
CRATE = ROOT / "rust" / "apex-core"
REPORT = ROOT / "reports" / "rust_build.json"
MIN_RUST = (1, 88)                     # rust/apex-core/Cargo.toml rust-version
STEP_TIMEOUT_S = 1800                  # the first build downloads and compiles every dependency
VC_COMPONENT = "Microsoft.VisualStudio.Component.VC.Tools.x86.x64"
MSVC_HELP = ("The Microsoft C++ build tools are missing, and Rust needs their linker on Windows. Install \"Build Tools for Visual "
             "Studio\" from https://visualstudio.microsoft.com/visual-cpp-build-tools/ with the \"Desktop development with C++\" "
             "workload, restart the PC, then queue rust_build again.")
RUST_HELP = "Rust is not installed: install rustup from https://rustup.rs (the default answers are right), then queue rust_build again."


def find_cargo(which: Callable = shutil.which, home: Optional[Path] = None, platform: str = sys.platform) -> Optional[str]:
    """cargo on PATH, else where rustup puts it (a job started from the Control Center may not have the shell's PATH)."""
    found = which("cargo")
    if found:
        return found
    p = Path(home or Path.home()) / ".cargo" / "bin" / ("cargo.exe" if platform == "win32" else "cargo")
    return str(p) if p.exists() else None


def rust_version(text: str) -> Optional[tuple]:
    m = re.search(r"rustc (\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def host_triple(text: str) -> str:
    m = re.search(r"^host:\s*(\S+)", text, re.M)
    return m.group(1) if m else ""


def msvc_tools(run: Callable, env: Dict[str, str], exists: Callable = os.path.exists) -> bool:
    """Visual Studio's own locator, which also finds a Build Tools install that is not on PATH (as cargo does)."""
    base = env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    vswhere = os.path.join(base, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    if not exists(vswhere):
        return False
    r = run([vswhere, "-latest", "-products", "*", "-requires", VC_COMPONENT, "-property", "installationPath"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    return r.returncode == 0 and bool((r.stdout or "").strip())


def in_venv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def _tail(s: Optional[str], n: int = 1500) -> str:
    return (s or "")[-n:]


def build(run: Callable = subprocess.run, which: Callable = shutil.which, platform: str = sys.platform, env: Optional[Dict[str, str]] = None,
          python: str = sys.executable, crate: Path = CRATE, home: Optional[Path] = None, exists: Callable = os.path.exists,
          check: bool = True) -> dict:
    """Every step in order; the first failure stops the build and says why. Returns the report."""
    env = dict(os.environ if env is None else env)
    steps: List[dict] = []
    out = {"ok": False, "steps": steps, "crate": str(crate), "python": python}

    def fail(msg: str) -> dict:
        out["message"] = msg
        return out

    def step(name: str, cmd: List[str], cwd: Optional[Path] = None) -> Optional[subprocess.CompletedProcess]:
        t0 = time.time()
        try:
            r = run(cmd, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=STEP_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as e:
            steps.append({"step": name, "ok": False, "seconds": round(time.time() - t0, 1), "error": f"{type(e).__name__}: {e}"})
            return None
        steps.append({"step": name, "ok": r.returncode == 0, "seconds": round(time.time() - t0, 1), "cmd": " ".join(cmd),
                      "output": _tail((r.stdout or "") + (r.stderr or ""))})
        return r

    cargo = find_cargo(which, home, platform)
    if not cargo:
        return fail(RUST_HELP)
    env["PATH"] = str(Path(cargo).parent) + os.pathsep + env.get("PATH", "")      # maturin finds the same cargo
    r = step("rustc", [str(Path(cargo).with_name("rustc.exe" if platform == "win32" else "rustc")), "-vV"])
    if r is None or r.returncode != 0:
        return fail("rustc did not run: reinstall Rust with rustup (https://rustup.rs), then queue rust_build again.")
    v, host = rust_version(r.stdout), host_triple(r.stdout)
    out.update({"rustc": v and ".".join(map(str, v)), "host": host})
    if v is None or v < MIN_RUST:
        return fail(f"Rust {'.'.join(map(str, v)) if v else '?'} is older than {'.'.join(map(str, MIN_RUST))}: the job can update it with "
                    "\"rustup update stable\"; run that once (or reinstall from https://rustup.rs), then queue rust_build again.")
    if platform == "win32" and "msvc" in host and not msvc_tools(run, env, exists):
        out["msvc"] = False
        return fail(MSVC_HELP)
    r = step("cargo build", [cargo, "build", "--release"], crate)
    if r is None or r.returncode != 0:
        hint = MSVC_HELP if r is not None and "link.exe" in ((r.stdout or "") + (r.stderr or "")) else "cargo build failed: see its output in this report."
        return fail(hint)
    r = step("maturin present", [python, "-m", "maturin", "--version"])
    if r is None or r.returncode != 0:
        user = [] if in_venv() else ["--user"]
        r = step("install maturin", [python, "-m", "pip", "install", *user, "maturin>=1.5,<2"])
        if r is None or r.returncode != 0:
            return fail("maturin (the Python wheel builder) could not be installed with pip: see the output in this report.")
    wheels = crate / "target" / "wheels"
    r = step("maturin build", [python, "-m", "maturin", "build", "--release", "--interpreter", python, "-o", str(wheels)], crate)
    if r is None or r.returncode != 0:
        return fail("maturin build failed: see its output in this report.")
    m = re.findall(r"Built wheel[^\n]*? to (\S+\.whl)", (r.stdout or "") + (r.stderr or ""))
    wheel = m[-1] if m else None
    if wheel is None:
        found = sorted(Path(wheels).glob("apex_core-*.whl"), key=lambda p: p.stat().st_mtime) if Path(wheels).exists() else []
        wheel = str(found[-1]) if found else None
    if wheel is None:
        return fail("maturin reported success but no wheel was found in rust/apex-core/target/wheels.")
    out["wheel"] = wheel
    user = [] if in_venv() else ["--user"]
    r = step("pip install", [python, "-m", "pip", "install", *user, "--force-reinstall", "--no-deps", wheel])
    if r is None or r.returncode != 0:
        return fail("the wheel could not be installed with pip: see its output in this report.")
    r = step("import", [python, "-c", "import apex_core; print(apex_core.version())"])
    if r is None or r.returncode != 0:
        return fail("the module installed but does not import: see the output in this report.")
    out["version"] = (r.stdout or "").strip()
    if check:
        r = step("parity check", [python, "-m", "apex.core_bridge", "bench"], ROOT)
        if r is None or r.returncode != 0:
            return fail("the module imports, but the Python-against-Rust check failed to run: see the output in this report.")
        try:
            bench = json.loads(r.stdout)
        except ValueError:
            return fail("the Python-against-Rust check printed something unreadable: see the output in this report.")
        out["bench"] = bench
        if bench.get("identical") != 1.0:
            return fail("the Rust results differ from the Python on this PC: set APEX_RUST_CORE=0 (or uninstall apex_core) and report it; "
                        "the studies keep using the Python until this passes.")
    out["ok"] = True
    out["message"] = f"apex_core {out['version']} is built and installed for {python}."
    return out


def main() -> int:
    t0 = time.time()
    rep = build()
    rep["seconds"] = round(time.time() - t0, 1)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    for s in rep["steps"]:
        print(f"{'ok  ' if s['ok'] else 'FAIL'} {s['step']} ({s['seconds']} s)")
    print(rep["message"])
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
