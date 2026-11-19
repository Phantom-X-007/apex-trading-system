"""scripts/prune_data.py: only compaction's retained originals, only old ones, only when the compacted copy is there."""
import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("prune_data", Path("scripts/prune_data.py"))
pd_ = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pd_)
NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)


def _w(p: Path, text="x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_old_originals_with_their_compacted_copy_go_and_everything_else_stays(tmp_path):
    hl = tmp_path / "hl"
    b = hl / "_before_compact"
    old_jsonl = _w(b / "outcomes_trades" / "2026-09-01.jsonl")
    _w(hl / "outcomes" / "trades" / "2026-09-01.jsonl.xz")
    old_parquet = _w(b / "tape" / "parquet" / "book" / "2026-09-02" / "05.csv.gz")
    _w(hl / "tape" / "book" / "2026-09-02" / "05.parquet")
    old_gzip = _w(b / "tape" / "trades" / "2026-09-03" / "06.csv.gz")
    _w(hl / "tape" / "trades" / "2026-09-03" / "06.csv.gz")
    no_copy = _w(b / "tape" / "parquet" / "bbo" / "2026-09-02" / "07.csv.gz")          # its parquet is missing
    empty_copy = _w(b / "outcomes_trades" / "2026-09-04.jsonl")
    _w(hl / "outcomes" / "trades" / "2026-09-04.jsonl.xz", "")                           # an empty compacted file is no copy
    recent = _w(b / "outcomes_trades" / "2026-11-10.jsonl")
    _w(hl / "outcomes" / "trades" / "2026-11-10.jsonl.xz")
    other = _w(b / "notes" / "keep.txt")
    found = pd_.plan(30, NOW, data=hl)
    assert sorted(found["delete"]) == sorted([old_jsonl, old_parquet, old_gzip])
    assert found["too_recent"] == 1 and found["unknown"] == 1 and len(found["kept_no_copy"]) == 2
    assert pd_.apply(found, data=hl) == 3
    assert not old_jsonl.exists() and not old_parquet.exists() and not old_gzip.exists()
    assert no_copy.exists() and empty_copy.exists() and recent.exists() and other.exists()
    assert (hl / "tape" / "trades" / "2026-09-03" / "06.csv.gz").exists() and (hl / "outcomes" / "trades" / "2026-09-01.jsonl.xz").exists()
    assert not (b / "tape" / "trades").exists()                                          # emptied folders go too


def test_too_short_a_window_is_refused_and_a_dry_run_deletes_nothing(tmp_path, capsys):
    with pytest.raises(ValueError):
        pd_.plan(3, NOW, data=tmp_path)
    hl = tmp_path / "hl"
    o = _w(hl / "_before_compact" / "outcomes_trades" / "2020-01-01.jsonl")
    _w(hl / "outcomes" / "trades" / "2020-01-01.jsonl.xz")
    assert pd_.main(["--data", str(hl)]) == 0 and o.exists() and '"originals": 1' in capsys.readouterr().out
