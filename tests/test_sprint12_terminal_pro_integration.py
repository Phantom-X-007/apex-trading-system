"""Offline tests for Sprint 12: APEX Terminal Pro Integration (/api/depth + ApexDepth, /tearsheet.html,
Bloomberg PORT analytics_pro, Live Theme Presets, and owner_preflight change.add_books detection)."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from apex.app import apex2_data as A2
from apex.app import server as S
from scripts import owner_preflight as OP
from tests.test_app import TOKEN, _req, root, server  # noqa: F401


def test_api_depth_endpoint_and_viewer_reserve(server, monkeypatch):
    A2._cache.clear()
    fake_book = {
        "levels": [
            [{"px": "100.0", "sz": "50"}, {"px": "99.5", "sz": "100"}],
            [{"px": "100.2", "sz": "40"}, {"px": "100.8", "sz": "120"}],
        ]
    }
    monkeypatch.setattr(A2, "_default_post", lambda body: fake_book)
    assert _req(server, "/api/depth?coin=BTC")[0] == 401
    code, body, _ = _req(server, "/api/depth?coin=BTC", headers={"X-APEX-Token": TOKEN})
    d = json.loads(body)
    assert code == 200 and d["ok"] is True
    assert d["analytics"]["best_bid"] == 100.0 and d["analytics"]["best_ask"] == 100.2
    assert d["analytics"]["spread_bp"] > 0 and len(d["analytics"]["impact_table"]) == 4

    # Invalid coin rejected before exchange call
    code_bad, body_bad, _ = _req(server, "/api/depth?coin=..%2Fsecret", headers={"X-APEX-Token": TOKEN})
    assert code_bad == 200 and json.loads(body_bad)["ok"] is False


def test_tearsheet_html_endpoint_authenticated_and_scrubbed(server, root, monkeypatch):
    A2._cache.clear()
    sd = root / "state" / "fund" / "hl_shadow"
    sd.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range("2026-10-01", periods=30, freq="D")
    pd.DataFrame({"net": [0.002 if i % 3 else -0.001 for i in range(30)]}, index=idx).to_parquet(sd / "hl_core_daily.parquet")

    assert _req(server, "/tearsheet.html")[0] == 401
    code, body, h = _req(server, "/tearsheet.html", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    html = body.decode("utf-8")
    assert code == 200 and h["Content-Type"].startswith("text/html")
    assert "APEX Terminal" in html
    assert "0x" not in html and "http://" not in html and "https://" not in html


def test_apex2_themes_and_port_analytics(tmp_path):
    A2._cache.clear()
    th = A2.themes()
    ids = {t["id"] for t in th}
    assert {"obsidian-acid", "bloomberg-amber", "institutional-slate", "midnight-cyan"} <= ids

    sd = tmp_path / "state" / "fund" / "hl_shadow"
    sd.mkdir(parents=True)
    idx = pd.date_range("2026-10-01", periods=25, freq="D")
    pd.DataFrame({"net": [0.0015 if i % 2 == 0 else -0.0005 for i in range(25)]}, index=idx).to_parquet(sd / "hl_core_daily.parquet")
    pa = A2.port_analytics(root=tmp_path, ttl_s=0.0)
    assert pa["primary"] == "hl_core"
    m = pa["books"]["hl_core"]["metrics"]
    assert m["days"] == 25 and m["sharpe"] is not None
    assert len(pa["books"]["hl_core"]["monthly"]) >= 1


def test_owner_preflight_detects_registry_change_add_books(tmp_path):
    lg_dir = tmp_path / "state" / "ledger"
    lg_dir.mkdir(parents=True)
    (lg_dir / "ledger.jsonl").write_text(
        json.dumps({"seq": 0, "t": "2026-11-08T00:00:00Z", "kind": "genesis", "registry": {"books": {"hl_core": {}, "full_stack_b": {}}}}) + "\n"
        + json.dumps({"seq": 270, "t": "2026-11-22T06:26:37Z", "kind": "registry", "change": {"add_books": {"pilot_core": {}}}}) + "\n",
        encoding="utf-8",
    )
    info = OP.inspect_ledger(tmp_path)
    assert info["pilot_registered"] is True
    assert "pilot_core" in info["registered_books"]
