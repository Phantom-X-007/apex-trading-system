"""Sprint 10 tests: Control Center 2.0 Evidence-to-Size Governor & Audit Safety Switches panels + read-only owner_preflight.py."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd

from apex.app import apex2_data as A2
import scripts.owner_preflight as preflight


def test_apex2_evidence_sizing_and_oms_switches_read_only(tmp_path):
    idx = pd.date_range("2026-11-01", periods=16, freq="D")
    p = tmp_path / "state/fund/hl_shadow/full_stack_b_daily.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(11)
    pd.DataFrame({"net": rng.normal(0.001, 0.004, 16)}, index=idx).to_parquet(p)

    ev = A2.evidence_sizing(root=tmp_path, ttl_s=0.0)
    assert ev["hard_cap_usd"] == 205_000.0
    assert ev["capacity_usd"] == 250_000.0
    by_name = {r["name"]: r for r in ev["rows"]}
    assert "pilot_twin" in by_name and "netted_pilot_twin" in by_name and "full_stack_b" in by_name
    assert by_name["full_stack_b"]["days"] == 16

    sw = A2.oms_switches(mainnet_dir=tmp_path / "state/mainnet", ideas_dir=tmp_path / "state/fund/paper_ideas")
    assert sw["total_count"] >= 20
    oms_rows = [s for s in sw["switches"] if s["group"] == "oms_switches.py"]       # the owner's 2026-12-01 launch sign-off: all but two ON
    assert oms_rows and all(s["on"] is (s["name"] not in {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"}) for s in oms_rows)
    from apex.tuesday_golive_preflight import ALL_OMS_SWITCHES
    assert [s["name"] for s in oms_rows] == list(ALL_OMS_SWITCHES)       # every switch of the file listed, in file order (was 19 of 21)
    assert not any(s["on"] for s in sw["switches"] if s["group"] != "oms_switches.py")     # config, TARGETS_AT_CLOSE: still OFF here
    assert sw["on_count"] == sum(s["on"] for s in oms_rows)
    names = {s["name"] for s in sw["switches"]}
    assert {"FRESH_MID", "EXIT_BAND", "TRANSFER_ADJUST", "CANONICAL_SPOT_ONLY", "TARGETS_AT_CLOSE"} <= names
    assert sw["paper_ideas"]["netted_pilot_twin"] is False


def test_apex2_page_includes_evidence_sizing_and_oms_switches():
    pg = A2.page()
    assert "evidence_sizing" in pg and "oms_switches" in pg
    assert isinstance(pg["evidence_sizing"], dict)
    assert isinstance(pg["oms_switches"], dict)


def test_v2_js_syntax_and_new_risk_panels():
    v2_js = Path("apex/app/static/v2/app.js")
    text = v2_js.read_text(encoding="utf-8")
    assert "function evidenceSizingHtml(" in text
    assert "function omsSwitchesHtml(" in text
    assert "Evidence-to-size governor" in text
    assert "Audit safety switches (read-only)" in text
    res = subprocess.run(["node", "--check", str(v2_js)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_owner_preflight_is_read_only_and_detects_ledger_and_data_hl(tmp_path):
    # Populate synthetic ledger + data/hl (no secrets)
    lg = tmp_path / "state/ledger/ledger.jsonl"
    lg.parent.mkdir(parents=True, exist_ok=True)
    lg.write_text(
        json.dumps({"kind": "register", "book": "hl_core", "ts": "2026-11-08T00:00:00Z", "hash": "abcdef1234567890"}) + "\n",
        encoding="utf-8",
    )
    hl_live = tmp_path / "data/hl/live/d1/BTC.parquet"
    hl_live.parent.mkdir(parents=True, exist_ok=True)
    hl_live.write_bytes(b"0" * 4096)

    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    data = preflight.collect(tmp_path)
    after = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert before == after  # strictly read-only

    assert data["ledger"]["lines"] == 1
    assert data["ledger"]["registered_books"] == ["hl_core"]
    assert data["ledger"]["pilot_registered"] is False
    assert data["data_hl"]["total_files"] == 1
    assert data["data_hl"]["secret_hits"] == []

    txt = preflight.format_report(data)
    assert "APEX Owner Preflight (READ-ONLY DRY RUN)" in txt
    assert "netted_pilot_twin=off" in txt
