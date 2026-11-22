"""Offline tests for Sprint 11: Unified APEX Terminal, TradingView Canvas Chart, Cross-Venue Arb Matrix,
Intafaced MM Desk, White-Label Brand/LP Tear Sheet, Pilot Ledger Registration, and Read-Only Snapshot Packager."""
from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pandas as pd
import pytest

from apex.app import apex2_data as A2
from apex.app import brand as BR
from apex.app import server as S
from apex.fund import ledger as LG
from apex.fund import ledger_verify as LV
from apex.fund import pilot_twin as PT
from scripts import owner_preflight as OP
from scripts import package_hl_snapshot as PKG


def test_brand_defaults_and_safe_override(tmp_path):
    d = BR.config(tmp_path / "missing.json")
    assert d["product_name"] == "APEX Terminal"
    assert d["custom_loaded"] is False
    assert len(d["editions_catalog"]) >= 3

    custom = tmp_path / "brand.json"
    custom.write_text(json.dumps({
        "product_name": "Alpha Fund Pro",
        "organization": "Acme Family Office",
        "accent": "#00ff88",
        "accent_alt": "javascript:alert(1)",
    }), encoding="utf-8")
    c = BR.config(custom)
    assert c["custom_loaded"] is True
    assert c["product_name"] == "Alpha Fund Pro"
    assert c["accent"] == "#00ff88"
    assert c["accent_alt"] == BR.DEFAULT_BRAND["accent_alt"]  # rejected unsafe CSS value


def test_cross_venue_matrix_annualises_each_venue_on_its_own_clock(tmp_path):
    """GROUND_TRUTH §1.2: 1h Hyperliquid rate vs 8h Binance rate must be annualised on each venue's own interval."""
    hl_dir = tmp_path / "hyperliquid"
    bin_dir = tmp_path / "binance"
    hl_dir.mkdir()
    bin_dir.mkdir()
    # HL 1h rate = 0.0001 -> 0.0001 * 24 * 365 = 0.876 (87.6% ann)
    # Binance 8h rate = 0.0001 -> 0.0001 * 3 * 365 = 0.1095 (10.95% ann)
    (hl_dir / "2026-11-22.jsonl").write_text(
        json.dumps({"coin": "BTC", "rate": 0.0001, "interval_h": 1, "t": "2026-11-22T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    (bin_dir / "2026-11-22.jsonl.gz").write_bytes(
        gzip.compress((json.dumps({"coin": "BTC", "rate": 0.0001, "interval_h": 8, "t": "2026-11-22T00:00:00Z"}) + "\n").encode("utf-8"))
    )
    A2._cache.clear()
    xm = A2.cross_venue_matrix(venues_dir=tmp_path, ttl_s=0.0)
    assert set(xm["connected_venues"]) >= {"hyperliquid", "binance"}
    assert len(xm["spreads"]) == 1
    sp = xm["spreads"][0]
    assert sp["coin"] == "BTC"
    assert sp["long_venue"] == "binance"
    assert sp["short_venue"] == "hyperliquid"
    assert abs(sp["long_ann"] - 0.1095) < 1e-3
    assert abs(sp["short_ann"] - 0.8760) < 1e-3
    assert abs(sp["ann_spread"] - 0.7665) < 1e-3
    assert sp["breakeven_days"] is not None and sp["breakeven_days"] > 0


def test_intafaced_mm_and_investor_tearsheet_viewer_safe(tmp_path):
    mm = A2.intafaced_mm(root=Path("."))
    assert mm["ready_modules"] == mm["total_modules"] >= 6
    assert mm["adapter_status"] == "decoupled_staged"
    assert mm["pilot_envelope"]["max_coin"] == 0.05

    lg_dir = tmp_path / "state" / "ledger"
    lg_dir.mkdir(parents=True)
    (lg_dir / "ledger.jsonl").write_text(
        json.dumps({"seq": 0, "t": "2026-11-08T00:00:00Z", "kind": "genesis", "registry": {"books": {"hl_core": {}, "full_stack_b": {}}}}) + "\n"
        + json.dumps({"seq": 1, "t": "2026-11-22T00:00:00Z", "kind": "registry", "change": {"add_books": {"pilot_core": {}}}}) + "\n",
        encoding="utf-8",
    )
    (lg_dir / "fills.json").write_text(json.dumps({"sources": {}}), encoding="utf-8")
    ts = A2.investor_tearsheet(root=tmp_path)
    assert ts["ledger_present"] is True
    assert ts["ledger_lines"] == 2
    assert ts["ledger_books"] == ["full_stack_b", "hl_core", "pilot_core"]
    assert ts["fills_chaining_on"] is True
    # Ensure viewer scrubbing never leaks paths or addresses
    scrubbed = S.for_viewer("/api/apex2", {"intafaced_mm": mm, "investor_tearsheet": ts, "brand": BR.config(tmp_path / "none.json")})
    assert "0x" not in json.dumps(scrubbed)


def test_chart_js_syntax_and_causal_indicators():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    chart_js = Path("apex/app/static/v2/chart.js")
    r = subprocess.run([node, "--check", str(chart_js)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr

    script = (
        f"const fs=require('fs'), vm=require('vm');"
        f"const ctx={{window:{{}}, globalThis:{{}}, Math, Number, Array, Object, String, isFinite, Date}};"
        f"ctx.window=ctx; vm.createContext(ctx);"
        f"vm.runInContext(fs.readFileSync({json.dumps(str(chart_js))}, 'utf8'), ctx);"
        f"const rows=[]; for(let i=0;i<60;i++) rows.push([1700000000000+i*3600000, 100+i, 102+i, 99+i, 101+i, 10+i]);"
        f"const e20 = ctx.ApexChart.calcEMA(rows, 20);"
        f"const vw = ctx.ApexChart.calcVWAP(rows);"
        f"const bb = ctx.ApexChart.calcBB(rows, 20, 2);"
        # Causal check: changing future bar 59 must not alter bar 30
        f"const rows2 = rows.map(r => r.slice()); rows2[59][4] = 99999;"
        f"const e20b = ctx.ApexChart.calcEMA(rows2, 20);"
        f"const bbb = ctx.ApexChart.calcBB(rows2, 20, 2);"
        f"console.log(JSON.stringify({{e30_eq: e20[30]===e20b[30], bb30_eq: bb.up[30]===bbb.up[30], vw_ok: vw[59]>100, bb_ok: bb.up[59]>bb.mid[59] && bb.mid[59]>bb.dn[59]}}));"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip())
    assert res == {"e30_eq": True, "bb30_eq": True, "vw_ok": True, "bb_ok": True}


def test_pilot_target_legs_and_ledger_registration_verifies_offline(tmp_path):
    body = {
        "as_of": "2026-11-22",
        "binance_sleeve_perps": {f"C{i}": (0.04 if i % 2 == 0 else -0.04) for i in range(60)},
        "hype_sleeve": {"spot_HYPE": 0.5, "perp_HYPE": -0.5},
    }
    legs = PT.pilot_target_legs(body, carry_mult=3.0, max_coin=0.05, max_gross=2.0)
    assert "spot:HYPE" not in legs
    assert all(abs(v) <= 0.05 + 1e-9 for v in legs.values())
    assert sum(abs(v) for v in legs.values()) <= 2.0 + 1e-6

    src = tmp_path / "hl_core_targets.json"
    src.write_text(json.dumps(body), encoding="utf-8")
    out_t = tmp_path / "pilot_core_targets.json"
    written = PT.write_pilot_targets(out_path=out_t, source_targets=src, now=pd.Timestamp("2026-11-22T06:00:00"))
    assert out_t.exists() and written["legs"] == legs

    # Seed a minimal valid genesis ledger and register pilot_core via registry_change
    lg_dir = tmp_path / "ledger"
    lg_dir.mkdir()
    reg = json.loads(json.dumps(LG.REGISTRY))
    reg["spot_pairs"] = {"spot:HYPE": "@107"}
    genesis = {"seq": 0, "t": "2026-11-21T00:00:00Z", "prev": LV.FIRST_PREV, "kind": "genesis", "registry": reg, "code": {"apex/fund/ledger.py": "abc"}}
    LG.append(lg_dir, genesis)

    spec = json.loads(json.dumps(LG.PILOT_CORE_BOOK))
    spec["targets"] = str(out_t)
    res = LG.registry_change(lg_dir, {"pilot_core": spec}, "test pilot reg", now=pd.Timestamp("2026-11-22T06:00:00Z"), send=lambda *a, **k: b"")
    assert res["status"] == "registered" and res["seq"] == 1
    replay = LV.replay(lg_dir, pin=False)
    assert replay["problems"] == []
    assert "pilot_core" in replay["registry"]["books"]


def test_package_hl_snapshot_excludes_tape_and_blocks_secrets(tmp_path):
    hl = tmp_path / "data" / "hl"
    (hl / "d1").mkdir(parents=True)
    (hl / "tape" / "bbo").mkdir(parents=True)
    (hl / "outcomes").mkdir(parents=True)
    (hl / "d1" / "BTC.parquet").write_bytes(b"PAR1mockdata")
    (hl / "tape" / "bbo" / "00.csv.gz").write_bytes(b"huge_tape")
    (hl / "outcomes" / "2026.jsonl").write_bytes(b"huge_outcomes")
    ml = tmp_path / "state" / "fund" / "hl_shadow" / "xs_ml_net.joblib"
    ml.parent.mkdir(parents=True)
    ml.write_bytes(b"MODELBYTES")

    out_tar = tmp_path / "reports" / "snap.tar.gz"
    dry = PKG.build_snapshot(tmp_path, out_tar, include_ml_model=True, apply=False)
    assert dry["file_count"] == 2 and dry["secret_hits"] == 0 and not out_tar.exists()

    built = PKG.build_snapshot(tmp_path, out_tar, include_ml_model=True, apply=True)
    assert out_tar.is_file() and Path(built["sha256_file"]).is_file() and Path(built["manifest_file"]).is_file()
    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
    assert names == {"data/hl/d1/BTC.parquet", "state/fund/hl_shadow/xs_ml_net.joblib"}

    # Secret file inside data/hl must hard-refuse packaging
    (hl / "d1" / "leaked.key").write_text("nope", encoding="utf-8")
    with pytest.raises(RuntimeError, match="secret pattern"):
        PKG.build_snapshot(tmp_path, out_tar, include_ml_model=False, apply=False)


def test_owner_preflight_detects_fills_json(tmp_path):
    lg_dir = tmp_path / "state" / "ledger"
    lg_dir.mkdir(parents=True)
    (lg_dir / "ledger.jsonl").write_text('{"seq":0,"t":"2026-11-22T00:00:00Z"}\n', encoding="utf-8")
    (lg_dir / "fills.json").write_text('{"sources":{}}\n', encoding="utf-8")
    info = OP.inspect_ledger(tmp_path)
    assert info["fills_on"] is True
