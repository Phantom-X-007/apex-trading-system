"""Wave 62 A9 (Lane A): every gate-recorder source carries its licensing status; undocumented endpoints are marked with a TODO."""
from __future__ import annotations

import pandas as pd

from apex import gate_recorder as gr


def test_every_source_has_a_licensing_entry_and_uses_its_endpoint():
    assert set(gr.SOURCE_LICENSING) == set(gr.SOURCES)
    for name, entry in gr.SOURCE_LICENSING.items():
        assert entry["status"] in (gr.DOCUMENTED, gr.UNDOCUMENTED) and entry["endpoint"].startswith("https://")
        if entry["status"] == gr.UNDOCUMENTED:
            assert entry["todo"].startswith("TODO(W62-A9)") and "documented equivalent" in entry["docs"]


def test_only_upbit_flags_is_documented():
    assert gr.undocumented_sources() == ["binance_borrow", "binance_gates", "upbit_wallets"]
    assert gr.SOURCE_LICENSING["upbit_flags"]["endpoint"] == "https://api.upbit.com/v1/market/all?is_details=true"


def test_fetchers_call_the_registered_endpoints(monkeypatch):
    seen = []

    def fake_get(url):
        seen.append(url)
        return []
    monkeypatch.setattr(gr, "_get", fake_get)
    for fn in gr.SOURCES.values():
        assert isinstance(fn(), pd.DataFrame)
    assert seen == [gr.SOURCE_LICENSING[k]["endpoint"] for k in gr.SOURCES]


def test_status_line_names_the_undocumented_sources(tmp_path):
    (tmp_path / "upbit_flags" / "2026-12-01").mkdir(parents=True)
    (tmp_path / "upbit_flags" / "2026-12-01" / "00.parquet").write_bytes(b"x")
    line = gr.status_line(tmp_path)
    assert "Undocumented endpoints (no rule until moved): binance_borrow, binance_gates, upbit_wallets." in line
