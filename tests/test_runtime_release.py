import importlib.util
import sys

import pytest

from apex import runtime_release as rr


def module(tmp_path):
    p = tmp_path / "demo.py"
    p.write_text("def f():\n    return 1\nclass C:\n    def method(self): return 2\n")
    spec = importlib.util.spec_from_file_location("release_demo", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_loaded_functions_match_fresh_source(tmp_path):
    m = module(tmp_path)
    f = rr.fingerprint(m)
    assert f["mismatched_functions"] == []
    assert set(f["loaded_functions"]) == {"f", "C.method"}
    report = rr.record("demo", [m], tmp_path / "records")
    assert report["pid"] > 0 and list((tmp_path / "records").glob("demo-*.json"))


def test_source_changed_after_import_is_refused(tmp_path):
    m = module(tmp_path)
    p = tmp_path / "demo.py"
    p.write_text(p.read_text().replace("return 1", "return 99"))
    assert rr.fingerprint(m)["mismatched_functions"] == ["f"]
    with pytest.raises(RuntimeError, match="loaded function"):
        rr.record("demo", [m], tmp_path / "records")
    assert not (tmp_path / "records").exists()
