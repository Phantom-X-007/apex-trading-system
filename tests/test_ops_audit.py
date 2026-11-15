import gzip
from datetime import datetime, timezone

import pytest

from apex import ops_audit as ops


def test_runtime_matches_exact_module_and_checkout(tmp_path):
    other = tmp_path / "other"
    rows = [{"service": "recorder", "pid": 1, "started": 0, "cwd": str(other)},
            {"service": "watch", "pid": 2, "started": 0, "cwd": str(tmp_path)}]
    p = tmp_path / "apex/live/fast_watch.py"
    p.parent.mkdir(parents=True)
    p.write_text("pass")
    r = ops.runtime(tmp_path, rows)
    assert r["recorder"]["status"] == "missing"
    assert r["watch"]["status"] == "running"
    assert r["watch"]["instances"][0]["source_newer_than_process"] == ["apex/live/fast_watch.py"]


def test_closed_hour_validation_excludes_partial_current_hour(tmp_path):
    folder = tmp_path / "bbo/2026-11-12"
    folder.mkdir(parents=True)
    (folder / "03.csv.gz").write_bytes(gzip.compress(b"time,coin\n1794452400000,BTC\n"))
    (folder / "04.csv.gz").write_bytes(b"incomplete active gzip")
    r = ops.tape_audit(tmp_path, datetime(2026, 11, 12, 4, 30, tzinfo=timezone.utc))
    assert r["bbo"]["status"] == "ok"
    assert r["bbo"]["rows"] == 1 and r["bbo"]["coins"] == 1
    assert r["trades"]["status"] == "missing"


@pytest.mark.parametrize("data", [b"time,coin\nnan,BTC\n", b"time,coin\n1,BTC,extra\n", b"foo,bar\n1,BTC\n"])
def test_bad_rows_never_report_valid(tmp_path, data):
    folder = tmp_path / "bbo/2026-11-12"
    folder.mkdir(parents=True)
    (folder / "03.csv.gz").write_bytes(gzip.compress(data))
    r = ops.tape_audit(tmp_path, datetime(2026, 11, 12, 4, 30, tzinfo=timezone.utc))
    assert r["bbo"]["status"] in ("invalid", "error")


def test_audit_reports_missing_services_and_rejects_naive_time(tmp_path):
    r = ops.audit(tmp_path, processes=[])
    assert "watch: missing" in r["attention"]
    with pytest.raises(ValueError, match="timezone"):
        ops.audit(tmp_path, now=datetime(2026, 11, 12), processes=[])


def test_inaccessible_process_inventory_is_unverified_not_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, 'process_snapshot', lambda: ([], 1))
    report = ops.audit(tmp_path)
    assert report['services']['recorder']['status'] == 'unverified'
    assert 'recorder: missing' not in report['attention']
