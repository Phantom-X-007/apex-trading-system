"""apex/sysmem.py: the memory check on the Linux server (hl_status reads it only on Windows)."""
import sys

from apex import sysmem


def test_linux_reads_available_memory_and_swap(tmp_path):
    m = tmp_path / "meminfo"
    m.write_text("MemTotal:  8000000 kB\nMemFree:  100 kB\nMemAvailable:  3000000 kB\nSwapTotal: 2000000 kB\nSwapFree:  1000000 kB\n")
    assert abs(sysmem.linux_free_gb(m, tmp_path / "nocgroup") - 4000000 * 1024 / 1e9) < 1e-9


def test_a_container_limit_caps_it(tmp_path):
    m = tmp_path / "meminfo"
    m.write_text("MemAvailable:  30000000 kB\nSwapFree: 0 kB\n")
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "memory.max").write_text("4000000000\n")
    (cg / "memory.current").write_text("3000000000\n")
    assert sysmem.linux_free_gb(m, cg) == 1.0
    (cg / "memory.max").write_text("max\n")
    assert sysmem.linux_free_gb(m, cg) > 30


def test_unreadable_is_none_never_an_error(tmp_path):
    assert sysmem.linux_free_gb(tmp_path / "absent") is None
    (tmp_path / "m").write_text("garbage")
    assert sysmem.linux_free_gb(tmp_path / "m") is None
    if sys.platform.startswith("linux"):
        assert sysmem.commit_free_gb() is not None and sysmem.commit_free_gb() > 0
