"""Offline regressions from the bounded recovery review; fixtures contain no secrets."""

import os

import pytest

from apex import recovery as r


@pytest.mark.parametrize("dirname", [".env", ".env.production", ".AWS", ".CODEX", ".CLAUDE", ".GIT"])
def test_secret_directory_descendants_are_excluded(tmp_path, dirname):
    root = tmp_path / "source"
    private = root / "configs" / dirname / "credentials.json"
    private.parent.mkdir(parents=True)
    private.write_text("fixture-private-content")
    public = root / "configs" / "public.json"
    public.write_text("fixture-public-content")

    archive = tmp_path / "backup.zip"
    report = r.create(root, archive, ["configs"])

    assert set(r.verify(archive)["files"]) == {"configs/public.json"}
    assert private.relative_to(root).as_posix() in report["excluded"]


@pytest.mark.parametrize("filename", [".ENV", ".ENV.production", ".Env.local"])
def test_environment_file_exclusion_is_case_insensitive(tmp_path, filename):
    root = tmp_path / "source"
    config = root / "configs"
    config.mkdir(parents=True)
    (config / filename).write_text("fixture-private-content")
    (config / "public.json").write_text("fixture-public-content")

    archive = tmp_path / "backup.zip"
    r.create(root, archive, ["configs"])

    assert set(r.verify(archive)["files"]) == {"configs/public.json"}


@pytest.mark.skipif(os.name != "nt", reason="Windows st_ctime records creation time")
def test_same_size_rewrite_with_preserved_mtime_prevents_publication(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    source = root / "positions.json"
    source.write_bytes(b"old")
    initial = source.stat()
    collect = r._collect
    calls = 0

    def mutate_before_recheck(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            source.write_bytes(b"new")
            os.utime(source, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        return collect(*args)

    monkeypatch.setattr(r, "_collect", mutate_before_recheck)
    archive = tmp_path / "backup.zip"
    with pytest.raises(RuntimeError, match="source changed"):
        r.create(root, archive, ["positions.json"])

    assert source.read_bytes() == b"new"
    assert not archive.exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junction reproduction")
def test_junction_source_cannot_import_files_outside_root(tmp_path):
    import _winapi

    root = tmp_path / "source"
    root.mkdir()
    outside = tmp_path / "outside-source"
    outside.mkdir()
    (outside / "credentials.json").write_text("fixture-private-content")
    junction = root / "configs"
    _winapi.CreateJunction(str(outside), str(junction))
    archive = tmp_path / "backup.zip"

    try:
        with pytest.raises(ValueError, match="symlink|junction|outside|reparse"):
            r.create(root, archive, ["configs"])
        assert not archive.exists()
    finally:
        # Remove only our junction; never traverse/delete its target.
        junction.rmdir()

    assert (outside / "credentials.json").read_text() == "fixture-private-content"
