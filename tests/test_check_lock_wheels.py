"""scripts/check_lock_wheels.py: the wheel check needs the internet, so here only what it asks pip and how it reads the answers."""
import importlib.util
import subprocess
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_lock_wheels", Path("scripts/check_lock_wheels.py"))
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)
ml_spec = importlib.util.spec_from_file_location("make_lock_w", Path("scripts/make_lock.py"))
ml = importlib.util.module_from_spec(ml_spec)
ml_spec.loader.exec_module(ml)


def test_it_asks_pip_for_wheels_only_for_the_pcs_and_the_servers_platform_and_python():
    pc = cw.command(["pip"], "numpy==2.2.6", "pc", "/tmp/x")
    assert pc[:2] == ["pip", "download"] and "--no-deps" in pc and pc[pc.index("--only-binary") + 1] == ":all:"
    assert pc[pc.index("--platform") + 1] == "win_amd64" and pc[pc.index("--python-version") + 1] == "3.13" and pc[-1] == "numpy==2.2.6"
    server = cw.command(["pip"], "numpy==2.2.6", "server", "/tmp/x")
    assert "manylinux2014_x86_64" in server and "install" not in server


def test_every_pin_is_checked_and_each_missing_one_is_named():
    pinned = cw.pins()
    assert len(pinned) == len(ml.read_lock()) and all("==" in p and not p.startswith("#") for p in pinned)
    asked = []

    def run(cmd, **kw):
        asked.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 1 if cmd[-1].startswith("numba==") else 0, "", "")
    gone = cw.missing("pc", pinned, run=run, pip=["pip"])
    assert asked == pinned and len(gone) == 1 and gone[0].startswith("numba==")


def test_the_binary_only_line_is_read_from_the_lock_file(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("# header\n# binary-only: numpy,coincurve\nnumpy==2.2.6\nrequests==2.34.2\ncoincurve==21.0.0\n", encoding="utf-8")
    assert ml.binary_only(lock) == ["numpy", "coincurve"] and ml.read_lock(lock) == {"numpy": "2.2.6", "requests": "2.34.2", "coincurve": "21.0.0"}
    (tmp_path / "none.lock").write_text("numpy==2.2.6\n", encoding="utf-8")
    assert ml.binary_only(tmp_path / "none.lock") == []
    assert cw.pins(lock) == ["numpy==2.2.6", "requests==2.34.2", "coincurve==21.0.0"]


def test_a_package_counts_as_compiled_by_its_wheel_tags_even_when_it_says_purelib(monkeypatch):
    """Fixtures, not this environment: coincurve's wheel says Root-Is-Purelib: true and ships .so files under a platform tag."""
    wheels = {"numpy": "Root-Is-Purelib: false\nTag: cp313-cp313-win_amd64\n",
              "coincurve": "Root-Is-Purelib: true\nTag: cp313-cp313-manylinux_2_17_x86_64\n",
              "requests": "Root-Is-Purelib: true\nTag: py3-none-any\n"}

    class Dist:
        def __init__(self, name):
            self.name = name

        def read_text(self, what):
            return wheels[self.name] if what == "WHEEL" else None

    def distribution(name):
        if name not in wheels:
            raise ml.metadata.PackageNotFoundError(name)
        return Dist(name)
    monkeypatch.setattr(ml.metadata, "distribution", distribution)
    pins = {"numpy": ("numpy", "2.2.6"), "coincurve": ("coincurve", "21.0.0"), "requests": ("requests", "2.34.2"), "absent": ("absent", "1")}
    assert ml.compiled(pins) == ["coincurve", "numpy"]
    assert "# binary-only: coincurve,numpy\n" in ml.render(pins)
