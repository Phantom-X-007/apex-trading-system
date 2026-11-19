"""requirements.lock: the pinned set the tests run with, used by the server image and the PC installer (scripts/make_lock.py)."""
import sys

import pytest
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("make_lock", Path("scripts/make_lock.py"))
ml = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ml)


@pytest.mark.skipif(sys.platform == "win32", reason="the lock is made in the Linux build environment; the PC's packages differ until APEX Install Packages runs")
def test_the_lock_is_the_closure_of_the_project_as_installed_here():
    """Fails when a dependency changed without `python scripts/make_lock.py --write` in the environment the suite passed in."""
    assert ml.read_lock() == {ml.canonicalize_name(n): v for n, v in ml.closure(ml.roots()).values()}
    assert ml.differences(ml.read_lock()) == []


def test_every_server_requirement_is_pinned_by_the_lock_and_none_is_pinned_twice():
    lock = ml.read_lock()
    for r in ml.roots():
        if r.name.lower() in {"pyyaml", "ccxt", "numba", "pandas", "eth-account", "pyarrow", "psutil", "websockets"}:
            assert ml.canonicalize_name(r.name) in lock, r.name
    server = [l.strip() for l in Path("deploy/requirements.txt").read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    assert server and not any(c in l for l in server for c in "=<>~")              # versions only in the lock: two pins drifted apart


def test_the_image_and_the_pc_installer_install_from_the_lock():
    docker = Path("deploy/Dockerfile").read_text(encoding="utf-8")
    assert "-r requirements.txt -c requirements.lock" in docker and "requirements.lock" in docker.split("RUN pip")[0]
    assert "!requirements.lock" in Path(".dockerignore").read_text(encoding="utf-8").splitlines()
    pc = Path("scripts/install_deps.ps1").read_text(encoding="utf-8")
    assert '"-r", "requirements.lock"' in pc and "make_lock.py --check" in pc
    assert "install_deps.ps1" in Path("APEX Install Packages.bat").read_text(encoding="utf-8")


def test_research_only_statsmodels_is_an_extra_not_a_dependency():
    import tomllib
    py = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert any(r.startswith("statsmodels") for r in py["optional-dependencies"]["research"])
    assert not any("statsmodels" in r for r in py["dependencies"])
