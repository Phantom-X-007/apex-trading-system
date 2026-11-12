import json
import zipfile

import pytest

from apex import recovery as r


def source(tmp_path):
    root = tmp_path / "source"
    (root / "state").mkdir(parents=True)
    (root / "state/positions.json").write_text('{"BTC": 2}')
    (root / "state/.env").write_text("secret")
    return root


def test_real_byte_roundtrip_and_secret_exclusion(tmp_path):
    root = source(tmp_path)
    archive = tmp_path / "backup.zip"
    report = r.create(root, archive, ["state"])
    assert report["files"] == 1 and report["excluded"] == ["state/.env"]
    restored = tmp_path / "restored"
    r.restore(archive, restored)
    assert (restored / "state/positions.json").read_bytes() == (root / "state/positions.json").read_bytes()
    assert not (restored / "state/.env").exists()


def test_no_archive_or_restore_overwrite(tmp_path):
    root = source(tmp_path)
    archive = tmp_path / "backup.zip"
    r.create(root, archive, ["state"])
    before = archive.read_bytes()
    with pytest.raises(FileExistsError):
        r.create(root, archive, ["state"])
    assert archive.read_bytes() == before
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(FileExistsError):
        r.restore(archive, target)


def test_source_changes_prevent_publication(tmp_path, monkeypatch):
    root = source(tmp_path)
    archive = tmp_path / "backup.zip"
    collect = r._collect
    calls = []
    def changed(*args):
        if calls:
            (root / "state/positions.json").write_text('{"BTC": 99}')
        calls.append(1)
        return collect(*args)
    monkeypatch.setattr(r, "_collect", changed)
    with pytest.raises(RuntimeError, match="source changed"):
        r.create(root, archive, ["state"])
    assert not archive.exists() and not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("name", ["../escape", "a/../../escape", "/absolute", "C:/escape", "a\\escape"])
def test_restore_rejects_unsafe_paths_before_writing(tmp_path, name):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(name, "bad")
        z.writestr("MANIFEST.json", json.dumps({"version": 1, "files": {name: {"bytes": 3, "sha256": "bad"}}}))
    with pytest.raises(ValueError):
        r.restore(archive, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_tampering_cannot_restore(tmp_path):
    root = source(tmp_path)
    archive = tmp_path / "backup.zip"
    r.create(root, archive, ["state"])
    m = r.verify(archive)
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("state/positions.json", b"x" * m["files"]["state/positions.json"]["bytes"])
        z.writestr("MANIFEST.json", json.dumps(m))
    with pytest.raises(ValueError, match="checksum"):
        r.restore(archive, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_failed_publication_keeps_source(tmp_path, monkeypatch):
    root = source(tmp_path)
    def fail(*args):
        raise OSError("publication interrupted")
    monkeypatch.setattr(r.os, "link", fail)
    with pytest.raises(OSError):
        r.create(root, tmp_path / "backup.zip", ["state"])
    assert (root / "state/positions.json").read_text() == '{"BTC": 2}'
    assert not list(tmp_path.glob("*.tmp"))
