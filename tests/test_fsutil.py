import pytest

from apex import fsutil


def test_a_replace_refused_for_a_moment_is_retried(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("new")
    dst.write_text("old")
    real, calls = fsutil.os.replace, []

    def refused_twice(a, b):
        calls.append(1)
        if len(calls) <= 2:
            raise PermissionError(13, "Access is denied")
        real(a, b)
    monkeypatch.setattr(fsutil.os, "replace", refused_twice)
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    fsutil.replace_retry(src, dst)
    assert dst.read_text() == "new" and len(calls) == 3


def test_a_replace_refused_for_good_still_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(fsutil.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError(13, "Access is denied")))
    monkeypatch.setattr(fsutil.time, "sleep", lambda s: None)
    with pytest.raises(PermissionError):
        fsutil.replace_retry(tmp_path / "x", tmp_path / "y", tries=3)
