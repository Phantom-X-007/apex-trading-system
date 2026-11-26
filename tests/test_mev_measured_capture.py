"""Measured MEV capture: the dry-run summarizer, the Control Center loader and the launch-hub panel. Every number shown comes from
recorded keeper scans of the real chain; nothing is projected until MEV_MEASURED_MIN_HOURS of coverage."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import apex2_data as A

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "apex" / "app" / "static" / "v2"
NODE = shutil.which("node")
_spec = importlib.util.spec_from_file_location("mev_measured_capture", ROOT / "scripts" / "mev_measured_capture.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def _ev(ts, spreads, **kw):
    return {"asOfUtc": ts, "mode": "DRY_RUN_VIRTUAL_EXECUTOR", "latencyMs": kw.pop("lat", 1000), "pairSpreads": spreads,
            "arbOpportunity": kw.pop("arb", None), "liquidationOpportunity": None, "liquidatableNow": 0,
            "closestBorrower": kw.pop("cb", None), **kw}


def _sp(buy, sell, spread, fee, pair="WHYPE/USDT0"):
    return {"pair": pair, "buy": buy, "sell": sell, "spreadBp": spread, "feeBp": fee, "executableNow": spread > fee}


EVENTS = [
    _ev("2026-11-25T13:00:00Z", [_sp("a5", "b30", 20.0, 35.0)], cb={"hf": 1.2}),
    _ev("2026-11-25T13:00:30Z", [_sp("b30", "a5", 40.0, 35.0)], lat=3000),          # orientation flipped: same pool pair
    _ev("2026-11-25T13:10:30Z", [_sp("a5", "b30", 10.0, 35.0)], cb={"hf": 1.11}),   # 10-minute outage before this scan
]
STATUS = {"mode": "DRY_RUN_VIRTUAL_EXECUTOR", "kitVersion": 2, "virtualExecutor": True, "armed": False, "pools": [{}, {}],
          "borrowersTracked": 54, "totals": {"simulatedOpportunities": 0, "wouldCaptureUsd": 0, "executed": 0}}


def test_summary_counts_coverage_without_outages_and_merges_flipped_pairs():
    r = M.summarize_session(EVENTS, STATUS, "scan err fetch failed\nscan err fetch failed\nok\n", source="x", rpc="public")
    assert r["coverage_hours"] == pytest.approx((30 + 60) / 3600, abs=1e-4)      # the 600 s gap counts as 60 s
    assert (r["scans_ok"], r["scans_failed"], r["hurdle_beat_scans"]) == (3, 2, 1)
    assert r["best_over_hurdle_bp"] == 5.0 and r["closest_hf_min"] == 1.11
    assert len(r["pairs"]) == 1 and r["pairs"][0]["pools"] == "a5 / b30" and r["pairs"][0]["beats"] == 1 and r["pairs"][0]["max_spread_bp"] == 40.0
    assert r["would_capture_usd"] == 0.0 and r["opportunities_priced"] == 0 and r["rpc"] == "public"
    assert M.summarize_session(EVENTS, STATUS, source="x") == M.summarize_session(list(reversed(EVENTS)), STATUS, source="x")


def test_summary_ignores_non_finite_and_malformed_rows():
    bad = EVENTS + [{"asOfUtc": "not a time"}, "junk", _ev("2026-11-25T13:11:00Z", [{"buy": "a5", "sell": "b30", "spreadBp": "nan", "feeBp": 35}])]
    r = M.summarize_session(bad, {"totals": {"wouldCaptureUsd": float("inf")}}, source="x")
    assert r["scans_ok"] == 4 and r["would_capture_usd"] == 0.0
    json.dumps(r, allow_nan=False)


def _ledger(tmp_path, sessions):
    p = tmp_path / "state" / "paper" / "mev_measured" / "sessions.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")


def test_loader_withholds_the_yearly_figure_below_24h(tmp_path):
    assert A._load_measured_mev(tmp_path)["available"] is False
    rec = M.summarize_session(EVENTS, {**STATUS, "totals": {"wouldCaptureUsd": 1.5, "simulatedOpportunities": 2}}, source="x", rpc="public")
    _ledger(tmp_path, [rec])
    m = A._load_measured_mev(tmp_path)
    assert m["available"] is True and m["provenance"] == "MEASURED_DRY_RUN_REAL_CHAIN"
    assert m["projected_12m_usd"] is None and m["hours_short"] == pytest.approx(24 - 0.03, abs=0.05)
    assert m["would_capture_usd"] == 1.5 and m["opportunities_priced"] == 2 and m["would_capture_usd_per_day"] > 0


def test_loader_annualises_only_with_enough_coverage_and_applies_the_haircut(tmp_path):
    rows = [{"session_id": str(i), "started_utc": f"2026-11-2{i}T00:00:00Z", "coverage_hours": 12.0, "would_capture_usd": 24.0,
             "scans_ok": 100, "scans_failed": 0, "pairs": []} for i in range(2)]
    _ledger(tmp_path, rows)
    m = A._load_measured_mev(tmp_path)
    assert m["coverage_hours"] == 24.0 and m["would_capture_usd_per_day"] == 48.0
    assert m["projected_12m_usd"] == round(48.0 * 365 * A.MEV_COMPETITION_HAIRCUT)


def test_loader_fails_closed_on_a_non_finite_ledger(tmp_path):
    p = tmp_path / "state" / "paper" / "mev_measured" / "sessions.json"
    p.parent.mkdir(parents=True)
    p.write_text('{"sessions": [{"coverage_hours": NaN}]}', encoding="utf-8")
    assert A._load_measured_mev(tmp_path)["available"] is False


def test_the_hub_payload_carries_no_projected_constants():
    src = (ROOT / "apex" / "app" / "apex2_data.py").read_text(encoding="utf-8")
    assert "projected_stages" not in src and "PROJECTED_HAIRCUTTED_LAUNCH_MODEL" not in src and "1,070%" not in src
    js = (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "CURVE_DATA" not in js and "stageMeta" not in js and "2,575%" not in js
    assert "10/10 tamper-locked" not in js and '" files tamper-locked"' in js          # the checklist names the real sealed-file count


HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const host = { innerHTML: "", querySelectorAll() { return []; }, querySelector() { return null; } };
const document = { body: { classList: { contains() { return false; } } }, querySelector(s) { return s === 'meta[name="apex-role"]' ? { content: "owner", getAttribute() { return "owner"; } } : null; } };
const sb = { window: {}, globalThis: {}, document, console, Math, Number, String, Array, Object, Date, JSON, WeakMap, Map, Set, RegExp, parseFloat, parseInt, isFinite, isNaN };
sb.window = sb; sb.globalThis = sb;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sb);
sb.window.ApexFrontier.mountLiveLaunchHub(host, JSON.parse(process.argv[2]), { moneyLabel: "Live", activeAccount: { ok: false } });
process.stdout.write(JSON.stringify({ html: host.innerHTML }));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_panel_renders_measured_numbers_escaped(tmp_path):
    rec = M.summarize_session(EVENTS, STATUS, "scan err x\n", source="x", rpc="public", label="run <img src=x onerror=alert(1)>")
    rec["pairs"][0]["pools"] = "<script>alert(1)</script> / b30"
    _ledger(tmp_path, [rec])
    gm = {"live_launch_hub": {"available": True, "security_and_readiness": {"locked_file_count": 14, "lock_sealed": True, "contract_compiled": True},
                              "live_mev_telemetry": {}, "live_engines_snapshot": {}, "measured_mev": A._load_measured_mev(tmp_path)}}
    res = subprocess.run([NODE, "-e", HARNESS, str(V2 / "frontier_viz.js"), json.dumps(gm)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stderr
    html = json.loads(res.stdout)["html"]
    assert 'data-measured-mev="1"' in html and "No yearly figure until <b>24 h</b>" in html and "0.0 h so far" in html
    assert "40.0 bp" in html and "fees 35 bp · over 1×" in html and "Priced Profitable by the Contract" in html
    assert "The public RPC failed 25% of scans" in html
    assert "<script>" not in html and "<img" not in html and "&lt;script&gt;" in html
