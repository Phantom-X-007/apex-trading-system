"""scripts/recorder_usage.py: finds recorders and their readers in a synthetic tree, marks the unread ones, and deletes nothing."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("recorder_usage", ROOT / "scripts" / "recorder_usage.py")
RU = importlib.util.module_from_spec(spec)
sys.modules["recorder_usage"] = RU
spec.loader.exec_module(RU)


def tree(tmp_path: Path) -> Path:
    (tmp_path / "apex").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "apex" / "foo_recorder.py").write_text(
        '"""Records foo."""\nfrom pathlib import Path\nROOT = Path("state") / "foo"\n\ndef run():\n    (ROOT / "a.json").write_text("{}")\n', encoding="utf-8")
    (tmp_path / "apex" / "bar_recorder.py").write_text(
        '"""Records bar."""\nimport pandas as pd\n\ndef run(df):\n    df.to_parquet("data/bar/x.parquet")\n', encoding="utf-8")
    (tmp_path / "apex" / "baz_recorder.py").write_text(
        '"""Records baz."""\nfrom pathlib import Path\nOUT = Path("state/baz")\n\ndef run():\n    OUT.mkdir(parents=True, exist_ok=True)\n', encoding="utf-8")
    (tmp_path / "apex" / "reader.py").write_text(
        'import json\nfrom pathlib import Path\n\ndef go():\n    return json.loads(Path("state/foo/a.json").read_text())\n', encoding="utf-8")
    (tmp_path / "apex" / "parent_reader.py").write_text(
        'import pandas as pd\n\ndef go():\n    return pd.read_parquet("data/bar/x.parquet")\n', encoding="utf-8")
    (tmp_path / "apex" / "importer.py").write_text("from apex.baz_recorder import OUT\n", encoding="utf-8")
    (tmp_path / "apex" / "shadow_book.py").write_text(
        '"""A shadow book that scores things.\n\nIt records nothing of its own on the first line."""\nfrom pathlib import Path\nPath("state/sb").mkdir()\n', encoding="utf-8")
    (tmp_path / "apex" / "writer_only.py").write_text('from pathlib import Path\nPath("state/foo").mkdir()\n', encoding="utf-8")   # not a recorder, and not a reader
    (tmp_path / "tests" / "test_x.py").write_text('import json\njson.loads(open("state/bar/x.json").read())\n', encoding="utf-8")
    (tmp_path / "scripts" / "keep.ps1").write_text("Get-Content state\\baz\\status.json\n", encoding="utf-8")
    return tmp_path


def by_name(rows):
    return {Path(r["recorder"]).stem: r for r in rows}


def test_finds_recorders_and_statuses(tmp_path):
    rows = by_name(RU.usage(tree(tmp_path)))
    assert set(rows) == {"foo_recorder", "bar_recorder", "baz_recorder"}          # the shadow book's first line does not say it records
    assert rows["foo_recorder"]["status"] == "READ" and rows["foo_recorder"]["readers"] == ["apex/reader.py"]
    assert rows["bar_recorder"]["status"] == "READ" and rows["bar_recorder"]["readers"] == ["apex/parent_reader.py"]
    assert rows["baz_recorder"]["readers"] == ["scripts/keep.ps1"]                   # a powershell reader counts


def test_unread_recorder_is_marked_and_tests_are_not_readers(tmp_path):
    root = tree(tmp_path)
    (root / "apex" / "parent_reader.py").unlink()
    rows = by_name(RU.usage(root))
    assert rows["bar_recorder"]["status"] == "NO READER"                                # tests/test_x.py names state/bar but is not a reader


def test_import_only_is_weaker_than_read(tmp_path):
    root = tree(tmp_path)
    (root / "scripts" / "keep.ps1").unlink()
    r = by_name(RU.usage(root))["baz_recorder"]
    assert r["status"] == "IMPORT ONLY" and r["via_import"] == ["apex/importer.py"]


def test_unread_sorted_first_and_table_names_them(tmp_path):
    root = tree(tmp_path)
    (root / "apex" / "parent_reader.py").unlink()
    rows = RU.usage(root)
    assert rows[0]["status"] == "NO READER"
    text = "\n".join(RU.table(rows))
    assert "NO READER" in text and "apex/bar_recorder.py" in text and "nothing is deleted" in text


def test_path_chain_and_fstring_normalised():
    m = RU.Module(Path("x.py"), "x.py", 'from pathlib import Path\nA = Path("state") / "a" / "b"\nB = f"data/x/{day}/y"\n')
    assert m.paths == {"state/a/b", "data/x"}


def test_touches_rules():
    assert RU.touches("state/a/b", "state/a")                      # a reader under the recorder's folder
    assert RU.touches("state/a/b/c", "state/a/b")
    assert not RU.touches("state/a", "state/ab")
    assert RU.touches("state/a/b", "state/a/b/c")                  # a reader of the parent (3 parts)
    assert not RU.touches("state/a", "state/a/b")                  # a two-part parent is too broad to count


def test_never_deletes_anything(tmp_path, capsys):
    root = tree(tmp_path)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert RU.main(["--root", str(root)]) == 0
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before
    assert "recorders" in capsys.readouterr().out


def test_real_repo_runs():
    rows = RU.usage(ROOT)
    assert rows and all(r["status"] in ("READ", "IMPORT ONLY", "NO READER") for r in rows)
