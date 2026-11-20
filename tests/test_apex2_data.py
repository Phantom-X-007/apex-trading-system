import json
from datetime import datetime, timezone

from apex.app import apex2_data as A


def test_the_apex2_page_reads_tables_and_files_only(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "LIQ", tmp_path / "none.json")
    A._cache.clear()
    monkeypatch.setattr(A, "SHADOW", tmp_path)
    p = A.page()
    names = {v["name"] for v in p["venues"]}
    assert {"hyperliquid", "binance", "icmarkets"} <= names and p["liquidation"] is None and p["trials"] > 0
    assert "stack_core" in p["runners"]["stack"]
    ic = next(v for v in A.venues(datetime(2026, 11, 21, 12, tzinfo=timezone.utc)) if v["name"] == "icmarkets")
    assert ic["now"]["open"] is False and "verified" not in ic
    json.dumps(p, default=str)
    src = open(A.__file__, encoding="utf-8").read()
    assert "requests" not in src
