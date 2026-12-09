"""Offline tests for the Ops Sentinel CLI writer, Control Center read-only telemetry loaders,
and the Control Center v2 Ops Sentinel & Margin Defense Telemetry HUD.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Tuple

import pytest

from apex import telemetry_spine as SPINE
from apex.app import data as D
from apex.app import server as S
from apex.app import version as V
from scripts import run_ops_sentinel as ROS
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "apex" / "app" / "static" / "v2"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"

ADDR = "0x1234567890abcdef1234567890abcdef12345678"
FAKE_PRIV = "0x" + "ab" * 32
FAKE_SK = "sk-live-secret9876543210abcdef"


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def _fake_post(responses: dict):
    def post(url, json=None, timeout=None):
        t = json["type"]
        key = (t, json.get("dex")) if "dex" in json else t
        if key not in responses:
            raise AssertionError(f"unexpected request {key!r}")
        return _Resp(responses[key])

    return post


class _StrictHtmlChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), v))


# ------------------------------------------------------------------ 1. scripts/run_ops_sentinel.py
def test_run_ops_sentinel_writes_atomically_and_returns_expected_exit_codes(tmp_path, monkeypatch):
    now_ms = 1_800_000_000_000
    now_iso = datetime.fromtimestamp(now_ms / 1000.0 - 600, tz=timezone.utc).isoformat()

    ldir = tmp_path / "state" / "ledger"
    ldir.mkdir(parents=True)
    (ldir / "ledger.jsonl").write_text(json.dumps({"at": now_iso, "hash": "abc"}) + "\n", encoding="utf-8")

    recon = tmp_path / "state" / "fund" / "ledger_verify.json"
    recon.parent.mkdir(parents=True)
    recon.write_text(json.dumps({"status": "OK", "checked_at_ms": now_ms}), encoding="utf-8")

    post_ok = _fake_post({
        "metaAndAssetCtxs": [{"universe": [{"name": "BTC"}]}, [{"funding": "0.0001", "openInterest": "10000", "markPx": "65000"}]],
        ("metaAndAssetCtxs", "xyz"): [{"universe": [{"name": "xyz:NVDA"}]}, [{"markPx": "140.0", "oraclePx": "140.0", "openInterest": "10000"}]],
    })
    out_file = tmp_path / "state" / "ops_sentinel.json"
    doc = ROS.run_and_write(
        out_path=out_file,
        ledger_dir=ldir,
        recon_path=recon,
        hip3_dexes=("xyz",),
        post=post_ok,
        now_ms=now_ms,
    )
    assert out_file.is_file()
    assert not list(out_file.parent.glob("*.tmp"))
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["schema"] == "apex.ops_sentinel.v1"
    assert saved["status"] == "OK"
    assert saved["alert_count"] == 0
    assert saved["written_utc"] == doc["written_utc"]

    # CLI main() with CRIT status (missing ledger) exits 2 and still writes the atomic JSON snapshot.
    monkeypatch.setattr(ROS.S.requests, "post", post_ok)
    crit_out = tmp_path / "state" / "ops_sentinel_crit.json"
    rc = ROS.main([
        "--root", str(tmp_path),
        "--out", str(crit_out),
        "--ledger-dir", str(tmp_path / "state" / "missing_ledger"),
        "--recon-path", str(recon),
        "--hip3-dexes", "xyz",
    ])
    assert rc == 2
    saved_crit = json.loads(crit_out.read_text(encoding="utf-8"))
    assert saved_crit["status"] == "CRIT"
    assert saved_crit["alert_count"] >= 1
    assert not list(crit_out.parent.glob("*.tmp"))


def test_run_ops_sentinel_script_is_read_only_with_zero_key_or_order_imports():
    src = (ROOT / "scripts" / "run_ops_sentinel.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
    for forbidden in ("apex.live", "eth_account", "ccxt", "hyperliquid", "web3"):
        assert all(not m.startswith(forbidden) for m in imports), f"forbidden import {forbidden} in {imports}"
    for key_ref in ("HL_MAINNET_AGENT_KEY", "HL_TESTNET_KEY", "PRIVATE_KEY", "sign_transaction"):
        assert key_ref not in src


# ------------------------------------------------------------------ 2. apex/app/data.py telemetry loaders
def test_ops_sentinel_snapshot_missing_corrupt_and_sanitized_viewer_safe(tmp_path):
    missing = D.ops_sentinel_snapshot(tmp_path / "ops_sentinel.json")
    assert missing["available"] is False and missing["status"] == "MISSING" and missing["alert_count"] == 0

    corrupt_p = tmp_path / "corrupt.json"
    corrupt_p.write_text("{broken json", encoding="utf-8")
    corrupt = D.ops_sentinel_snapshot(corrupt_p)
    assert corrupt["available"] is False and corrupt["status"] == "CRIT" and corrupt["error_count"] == 1

    # Raw report trying to claim OK while carrying CRIT alert + raw 0x address + private key + sk token + host path
    p = tmp_path / "ops_sentinel.json"
    p.write_text(json.dumps({
        "schema": "apex.ops_sentinel.v1",
        "checked_at_ms": 1_800_000_000_000,
        "status": "OK",
        "alert_count": 2,
        "alerts": [
            {
                "check": "agent_expiry",
                "severity": "CRIT",
                "subject": f"wallet {ADDR}",
                "message": f"key {FAKE_PRIV} token {FAKE_SK} expires in 1.25d",
                "value": "1.25",
            },
            {
                "check": "ledger_freshness",
                "severity": "WARN",
                "subject": "C:\\Users\\alice\\apex\\state\\ledger\\ledger.jsonl",
                "message": "ledger tail is 5.50h old",
                "value": "5.50",
            },
        ],
        "errors": [f"hip3_oracle: failed for {ADDR} in C:\\Users\\alice\\secret.txt"],
    }), encoding="utf-8")

    snap = D.ops_sentinel_snapshot(p)
    dumped = json.dumps(snap, allow_nan=False, ensure_ascii=False)
    assert snap["available"] is True
    assert snap["status"] == "CRIT"  # fail-closed upgrade over raw "OK"
    assert snap["crit_count"] == 1 and snap["warn_count"] == 1 and snap["alert_count"] == 2
    assert ADDR not in dumped
    assert f"{ADDR[:6]}…{ADDR[-4:]}" in dumped
    assert FAKE_PRIV not in dumped and "ababab" not in dumped
    assert FAKE_SK not in dumped
    assert "alice" not in dumped
    assert snap["alerts"][1]["subject"] == "state/ledger/ledger.jsonl"
    by_check = {c["check"]: c["status"] for c in snap["checks"]}
    assert by_check["agent_expiry"] == "CRIT"
    assert by_check["ledger_freshness"] == "WARN"
    assert by_check["hip3_oracle"] == "WARN"
    assert by_check["funding_cap"] == "OK"
    assert by_check["recon"] == "OK"


def test_carry_margin_defense_snapshot_aggregates_worst_state_and_handles_edge_cases(tmp_path):
    empty = D.carry_margin_defense_snapshot(tmp_path / "carry_exec")
    assert empty["available"] is False and empty["state"] == "UNAVAILABLE" and empty["executor_count"] == 0

    base = tmp_path / "carry_exec"
    (base / "bn_hl_testnet").mkdir(parents=True)
    (base / "bn_hl_testnet" / "status.json").write_text(json.dumps({
        "env": "testnet",
        "wall_ms": 1_800_000_000_000,
        "flags": {"halt": False, "flatten": False, "reduce_only": False},
        "venue_ok": {"binance": True, "hyperliquid": True},
        "margin_defense": {"state": "GREEN", "coin": "BTC", "d_sigma": "5.40", "reason": ""},
        "pairs": {"BTC": {"status": "HELD", "broken": False}, "ETH": {"status": "FLAT", "broken": False}},
        "blockers": [],
        "invariants": [],
    }), encoding="utf-8")

    (base / "bn_hl_stress").mkdir(parents=True)
    (base / "bn_hl_stress" / "status.json").write_text(json.dumps({
        "env": "staging",
        "wall_ms": 1_800_000_000_000,
        "flags": {"halt": True, "flatten": False, "reduce_only": True},
        "venue_ok": {"binance": True, "hyperliquid": True},
        "margin_defense": {"state": "BLACK", "coin": "SOL", "d_sigma": "1.35", "reason": f"SOL liq distance 1.35s for {ADDR}"},
        "pairs": {"SOL": {"status": "EXITING", "broken": True}},
        "blockers": ["margin_defense BLACK"],
        "invariants": [],
    }), encoding="utf-8")

    (base / "bn_hl_corrupt").mkdir(parents=True)
    (base / "bn_hl_corrupt" / "status.json").write_text("not-json", encoding="utf-8")

    # Hidden dir should be skipped
    (base / "_archive").mkdir(parents=True)
    (base / "_archive" / "status.json").write_text(json.dumps({"margin_defense": {"state": "RED"}}), encoding="utf-8")

    snap = D.carry_margin_defense_snapshot(base)
    dumped = json.dumps(snap, allow_nan=False, ensure_ascii=False)
    assert snap["available"] is True
    assert snap["state"] == "BLACK"
    assert snap["coin"] == "SOL"
    assert snap["d_sigma"] == 1.35
    assert snap["executor_count"] == 3
    assert ADDR not in dumped and f"{ADDR[:6]}…{ADDR[-4:]}" in dumped
    by_name = {ex["name"]: ex for ex in snap["executors"]}
    assert by_name["bn_hl_testnet"]["pairs_open"] == 1 and by_name["bn_hl_testnet"]["pairs_total"] == 2
    assert by_name["bn_hl_stress"]["flags"] == {"halt": True, "flatten": False, "reduce_only": True}
    assert by_name["bn_hl_stress"]["broken_pairs"] == 1
    assert by_name["bn_hl_corrupt"]["state"] == "UNKNOWN"


def test_catalog_manifest_snapshot_omits_host_paths_and_full_64hex(tmp_path):
    missing = D.catalog_manifest_snapshot(tmp_path / "catalog_manifest.json")
    assert missing["available"] is False and missing["dataset_count"] == 0

    sha = "a1b2c3d4e5f6" + "0" * 52
    mp = tmp_path / "catalog_manifest.json"
    mp.write_text(json.dumps({
        "schema": "apex.data_catalog.manifest.v1",
        "generated_utc": "2026-11-26T10:00:00+00:00",
        "root": "C:/Users/alice/secret-repo/data",
        "db_path": "C:/Users/alice/secret-repo/state/catalog.duckdb",
        "dataset_count": 2,
        "total_files": 5,
        "total_bytes": 2 * 1024 * 1024,
        "views_created": ["funding", "hl_tape_trades_csv"],
        "views_skipped": [],
        "datasets": [
            {
                "name": "funding",
                "fmt": "parquet",
                "glob_pattern": "C:/Users/alice/secret-repo/data/funding/*.parquet",
                "file_count": 3,
                "total_bytes": 1_500_000,
                "hive_partitioning": False,
                "dataset_sha256": sha,
            },
            {
                "name": "hl_tape_trades_csv",
                "fmt": "csv_gz",
                "glob_pattern": "C:/Users/alice/secret-repo/data/hl/tape/trades/**/*.csv.gz",
                "file_count": 2,
                "total_bytes": 597_152,
                "hive_partitioning": True,
            },
        ],
    }), encoding="utf-8")

    snap = D.catalog_manifest_snapshot(mp)
    dumped = json.dumps(snap, allow_nan=False)
    assert snap["available"] is True
    assert snap["dataset_count"] == 2
    assert snap["total_files"] == 5
    assert snap["total_mb"] == 2.0
    assert snap["views_created_count"] == 2 and snap["views_skipped_count"] == 0
    assert snap["hashed_datasets"] == 1
    assert snap["formats"] == {"parquet": 1, "csv_gz": 1}
    assert snap["datasets"][0]["name"] == "funding"
    assert snap["datasets"][0]["sha12"] == "a1b2c3d4e5f6"
    assert "alice" not in dumped and "glob_pattern" not in dumped and "db_path" not in dumped
    assert sha not in dumped  # never expose raw 64-hex digests


def test_telemetry_spine_snapshot_missing_corrupt_schema_and_real_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "now_utc", lambda: 1_800_000_060.0)

    missing = D.telemetry_spine_snapshot(tmp_path / "telemetry_spine.json")
    assert missing["available"] is False and missing["status"] == "MISSING" and missing["error"] is None

    corrupt_p = tmp_path / "corrupt_spine.json"
    corrupt_p.write_text("{broken", encoding="utf-8")
    corrupt = D.telemetry_spine_snapshot(corrupt_p)
    assert corrupt["available"] is False and corrupt["status"] == "CRIT" and corrupt["error_count"] == 1

    bad_schema_p = tmp_path / "bad_schema.json"
    bad_schema_p.write_text(json.dumps({"schema": "other.v9", "generated_ms": 1_800_000_000_000}), encoding="utf-8")
    bad_schema = D.telemetry_spine_snapshot(bad_schema_p)
    assert bad_schema["available"] is False and bad_schema["status"] == "CRIT"

    # Build a canonical hash-stamped snapshot via apex.telemetry_spine.build_snapshot()
    feeds = {
        "hyperliquid": [{"universe": [{"name": "BTC"}, {"name": "ETH"}]}, [{"funding": "0.0045", "markPx": "100"}, {"funding": "0.0001", "markPx": "200"}]],
        "xyz": [{"universe": [{"name": "xyz:NVDA"}]}, [{"markPx": "101.85", "oraclePx": "100", "openInterest": "12000"}]],
        "io": [{"universe": [{"name": "io:IDLE"}]}, [{"openInterest": "0"}]],
        "para": [{"universe": [{"name": "para:IDLE"}]}, [{"openInterest": "0"}]],
        "premiumIndex": [
            {"symbol": "BTCUSDT", "lastFundingRate": "0.024", "markPrice": "100.15"},
            {"symbol": "ETHUSDT", "lastFundingRate": "0.0008", "markPrice": "200.40"},
        ],
        "fundingInfo": [{"symbol": "BTCUSDT", "fundingIntervalHours": 4}],
        "bookTicker": {"symbol": "USDCUSDT", "bidPrice": "1.0014", "askPrice": "1.0016"},
        "tickers": {"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": "0.0008", "fundingIntervalHour": "4"}]}},
    }

    def fake_get(url, *, params, timeout):
        key = url.rsplit("/", 1)[-1]
        return feeds[key]

    def fake_post(url, *, json, timeout):
        return feeds[json.get("dex", "hyperliquid")]

    built = SPINE.build_snapshot(get=fake_get, post=fake_post, now_ms=1_800_000_000_000)
    sp_path = tmp_path / "telemetry_spine.json"
    sp_path.write_text(json.dumps(built), encoding="utf-8")

    snap = D.telemetry_spine_snapshot(sp_path)
    dumped = json.dumps(snap, allow_nan=False, ensure_ascii=False)
    assert snap["available"] is True
    assert snap["status"] == "CRIT"  # xyz:NVDA dislocation is +185.0 bp >= 150 bp
    assert snap["stale"] is False and snap["age_s"] == 60.0
    assert snap["hashed"] is True and snap["hash_verified"] is True
    assert snap["sha12"] == built["snapshot_sha256"][:12]
    assert built["snapshot_sha256"] not in dumped  # never expose full 64-hex hash
    assert snap["usdc_usdt_mid"] == 1.0015
    assert snap["usdc_usdt_basis_bp"] == 15.0
    assert snap["cap_pin_count"] == 1
    assert snap["top_funding"]["coin"] == "BTC"
    assert snap["top_funding"]["hl_cap_pin"] is True
    assert snap["top_funding"]["cex_venue"] == "bybit"  # |+43 bp/h| > |-15 bp/h|
    assert snap["top_funding"]["spread_bp_h"] == 43.0
    assert snap["top_hip3"]["coin"] == "xyz:NVDA"
    assert snap["top_hip3"]["dislocation_bp"] == 185.0
    assert snap["dead_dexes"] == ["io", "para"]
    assert snap["top_basis"]["coin"] == "ETH"
    assert snap["top_basis"]["adjusted_bp"] == 5.0

    # Calm fresh snapshot reports status OK
    calm_payload = {
        "schema": "apex.telemetry_spine.v1",
        "generated_ms": 1_800_000_000_000,
        "usdc_usdt_mid": "1.0002",
        "usdc_usdt_basis_bp": "2.0",
        "funding_spreads": [
            {"coin": "ETH", "hl_rate_1h": "0.0001", "hl_rate_annualized": "0.876", "hl_cap_pin": False,
             "binance": {"rate": "0.0008", "interval_hours": "8", "rate_1h": "0.0001", "rate_annualized": "0.876", "spread_bp_h": "0", "spread_annualized": "0"}},
        ],
        "basis_adjusted_spreads": [],
        "hip3_dislocations": {"markets": [{"dex": "xyz", "coin": "xyz:NVDA", "oi_usd": "800000", "dislocation_bp": "12.5"}], "dead_dexes": []},
        "errors": [],
    }
    calm_canon = json.dumps(calm_payload, sort_keys=True, separators=(",", ":"))
    calm_payload["snapshot_sha256"] = hashlib.sha256(calm_canon.encode("utf-8")).hexdigest()
    calm_p = tmp_path / "calm_spine.json"
    calm_p.write_text(json.dumps(calm_payload), encoding="utf-8")
    calm = D.telemetry_spine_snapshot(calm_p)
    assert calm["status"] == "OK" and calm["stale"] is False and calm["hash_verified"] is True

    # Stale snapshot upgrades fail-closed to WARN
    monkeypatch.setattr(D, "now_utc", lambda: 1_800_003_600.0)  # +1h old
    stale_snap = D.telemetry_spine_snapshot(calm_p)
    assert stale_snap["stale"] is True and stale_snap["status"] == "WARN"


def test_telemetry_spine_snapshot_redacts_secrets_and_fails_closed_on_bad_values(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "now_utc", lambda: 1_800_000_030.0)
    raw_doc = {
        "schema": "apex.telemetry_spine.v1",
        "generated_ms": 1_800_000_000_000,
        "usdc_usdt_mid": "1.50",        # outside [0.90, 1.10] -> rejected to None
        "usdc_usdt_basis_bp": "NaN",    # non-finite -> rejected to None
        "funding_spreads": [
            {
                "coin": f"MOVE {ADDR}",
                "hl_rate_1h": "0.0046",  # >= 0.0045 -> fail-closed hl_cap_pin upgrade even if raw says False
                "hl_rate_annualized": "Infinity",
                "hl_cap_pin": False,
                "binance": {"spread_bp_h": True, "spread_annualized": "NaN"},  # bool/NaN ignored
            },
        ],
        "basis_adjusted_spreads": [
            {"coin": "BTC", "raw_bp": "NaN", "adjusted_bp": "Inf"},
        ],
        "hip3_dislocations": {
            "markets": [
                {"dex": "xyz", "coin": "xyz:BAD", "dislocation_bp": "NaN", "oi_usd": "1000000"},
                {"dex": "xyz", "coin": "xyz:GOOD", "dislocation_bp": "65.5", "oi_usd": "-5"},
            ],
            "dead_dexes": [f"para {ADDR}"],
        },
        "errors": [
            {"source": "binance_spot", "coin": "BTC", "error": f"key {FAKE_PRIV} token {FAKE_SK} in C:\\Users\\alice\\secret.json"},
        ],
        "snapshot_sha256": "deadbeef" * 8,  # tampered 64-hex digest
    }
    p = tmp_path / "dirty_spine.json"
    p.write_text(json.dumps(raw_doc), encoding="utf-8")

    snap = D.telemetry_spine_snapshot(p)
    dumped = json.dumps(snap, allow_nan=False, ensure_ascii=False)
    assert snap["available"] is True
    assert snap["status"] == "WARN"
    assert snap["usdc_usdt_mid"] is None and snap["usdc_usdt_basis_bp"] is None
    assert snap["cap_pin_count"] == 1
    assert snap["top_funding"]["hl_cap_pin"] is True
    assert snap["top_funding"]["hl_ann_pct"] is None
    assert snap["top_funding"]["cex_venue"] is None
    assert snap["basis_count"] == 0
    assert snap["hip3_market_count"] == 1
    assert snap["top_hip3"]["coin"] == "xyz:GOOD" and snap["top_hip3"]["oi_usd"] is None
    assert snap["hash_verified"] is False
    assert snap["sha12"] == "deadbeefdead"
    assert ("deadbeef" * 8) not in dumped
    assert ADDR not in dumped and f"{ADDR[:6]}…{ADDR[-4:]}" in dumped
    assert FAKE_PRIV not in dumped and "ababab" not in dumped
    assert FAKE_SK not in dumped
    assert "alice" not in dumped

    # ops_telemetry() bundles all 5 snapshots cleanly
    bundle = D.ops_telemetry()
    assert set(bundle.keys()) == {"ops_sentinel", "margin_defense", "data_lake", "telemetry_spine", "intel_workbench"}


# ------------------------------------------------------------------ 3. HTTP /api/overview & viewer isolation
def test_overview_and_services_expose_viewer_safe_telemetry_while_preserving_rbac(server, root, phones):
    _, _, vtok = phones
    st = root / "state"
    (st / "ops_sentinel.json").write_text(json.dumps({
        "schema": "apex.ops_sentinel.v1",
        "checked_at_ms": 1_800_000_000_000,
        "status": "WARN",
        "alert_count": 1,
        "alerts": [{"check": "funding_cap", "severity": "WARN", "subject": f"MOVE {ADDR}", "message": f"pinned {FAKE_PRIV}"}],
        "errors": [],
    }), encoding="utf-8")
    ce = st / "carry_exec" / "testnet"
    ce.mkdir(parents=True)
    (ce / "status.json").write_text(json.dumps({
        "env": "testnet",
        "wall_ms": 1_800_000_000_000,
        "margin_defense": {"state": "AMBER", "coin": "ETH", "d_sigma": "3.42", "reason": "ETH liq distance 3.42s < 4s"},
        "flags": {"halt": False, "flatten": False, "reduce_only": False},
        "pairs": {"ETH": {"status": "HELD"}},
    }), encoding="utf-8")
    (st / "catalog_manifest.json").write_text(json.dumps({
        "schema": "apex.data_catalog.manifest.v1",
        "generated_utc": "2026-11-26T10:00:00+00:00",
        "root": str(root / "data"),
        "dataset_count": 1,
        "total_files": 4,
        "total_bytes": 4096,
        "views_created": ["funding"],
        "views_skipped": [],
        "datasets": [{"name": "funding", "fmt": "parquet", "file_count": 4, "total_bytes": 4096}],
    }), encoding="utf-8")
    spine_doc = {
        "schema": "apex.telemetry_spine.v1",
        "generated_ms": 1_800_000_000_000,
        "usdc_usdt_mid": "1.0012",
        "usdc_usdt_basis_bp": "12.0",
        "funding_spreads": [
            {
                "coin": "BTC",
                "hl_rate_1h": "0.0045",
                "hl_rate_annualized": "39.42",
                "hl_cap_pin": True,
                "binance": {"rate": "0.024", "interval_hours": "4", "rate_1h": "0.006", "rate_annualized": "52.56", "spread_bp_h": "-15", "spread_annualized": "-13.14"},
            }
        ],
        "basis_adjusted_spreads": [{"coin": "BTC", "raw_bp": "15", "usdc_usdt_basis_bp": "12", "adjusted_bp": "3"}],
        "hip3_dislocations": {"markets": [{"dex": "xyz", "coin": "xyz:NVDA", "oi_usd": "750000", "dislocation_bp": "62.5"}], "dead_dexes": ["para"]},
        "errors": [{"source": "bybit", "error": f"wallet {ADDR} key {FAKE_PRIV} at {root / 'state' / 'secret.json'}"}],
    }
    spine_doc["snapshot_sha256"] = hashlib.sha256(json.dumps(spine_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    (st / "telemetry_spine.json").write_text(json.dumps(spine_doc), encoding="utf-8")

    # Viewer receives viewer-safe telemetry via /api/overview; /api/services stays 403 OWNER_ONLY.
    code_v, body_v, _ = _req(server, "/api/overview", headers={"X-APEX-Token": vtok})
    assert code_v == 200
    txt_v = body_v.decode("utf-8")
    ov_v = json.loads(txt_v)
    assert ov_v["ops_sentinel"]["status"] == "WARN"
    assert ov_v["margin_defense"]["state"] == "AMBER" and ov_v["margin_defense"]["coin"] == "ETH"
    assert ov_v["data_lake"]["dataset_count"] == 1
    assert ov_v["telemetry_spine"]["available"] is True
    assert ov_v["telemetry_spine"]["usdc_usdt_basis_bp"] == 12.0
    assert ov_v["telemetry_spine"]["top_funding"]["coin"] == "BTC"
    assert ov_v["telemetry_spine"]["top_hip3"]["coin"] == "xyz:NVDA"
    assert spine_doc["snapshot_sha256"] not in txt_v
    assert ADDR not in txt_v and FAKE_PRIV not in txt_v and str(root) not in txt_v

    code_svc_v, _, _ = _req(server, "/api/services", headers={"X-APEX-Token": vtok})
    assert code_svc_v == 403

    code_svc_o, body_svc_o, _ = _req(server, "/api/services", headers={"X-APEX-Token": TOKEN})
    assert code_svc_o == 200
    svc_o = json.loads(body_svc_o)
    assert svc_o["ops_sentinel"]["status"] == "WARN"
    assert svc_o["margin_defense"]["state"] == "AMBER"
    assert svc_o["data_lake"]["total_files"] == 4
    assert svc_o["telemetry_spine"]["usdc_usdt_basis_bp"] == 12.0
    assert svc_o["telemetry_spine"]["cap_pin_count"] == 1


# ------------------------------------------------------------------ 4. Node VM UI render & XSS safety
HUD_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const role = process.argv[4] || "owner";
const el = () => ({ innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "", dataset: {}, style: {},
  classList: { add() {}, remove() {} }, addEventListener() {}, appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {} });
const els = {};
const document = {
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || el())),
  querySelectorAll: () => [], addEventListener() {}, body: el(), hidden: false, activeElement: null, title: "",
};
const store = {};
const ctx = {
  document, window: { addEventListener() {} }, location: { hash: "#/risk", hostname: "127.0.0.1" }, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, isFinite,
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + "\n;globalThis.__T = { DATA, UI, PAGES, opsSentinelHudHtml };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };
T.UI.money = "testnet";
const out = {
  risk: T.PAGES.risk.render({ sec: "risk" }),
  system: T.PAGES.system.render({ sec: "system", tab: "status" }),
  hudDirect: T.opsSentinelHudHtml(fx["/api/overview"], { at: now, cached: false }),
};
process.stdout.write(JSON.stringify(out));
"""


def _render_hud(tmp_path: Path, fx: dict, role: str = "owner") -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    h = tmp_path / f"hud_{role}.js"
    f = tmp_path / f"fx_{role}.json"
    h.write_text(HUD_HARNESS, encoding="utf-8")
    f.write_text(json.dumps(fx), encoding="utf-8")
    r = subprocess.run([node, str(h), str(V2 / "app.js"), str(f), role], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _base_fx(overview: dict, services: dict | None = None) -> dict:
    return {
        "/api/desk": {"testnet_runner": "stack_core", "active": "testnet", "live": {"ok": True, "venue": "HL testnet", "equity": 10000, "open": [], "feed": [], "closed": []}, "open": [], "trades": [], "closed": []},
        "/api/runners": {"runners": [{"name": "stack_core/testnet", "testnet": True, "flags": {}}]},
        "/api/mainnet": {"armed": False, "config": {"cap_usd": 1000}},
        "/api/apex2": {"venues": [], "trials": 320, "clone_groups": {"groups": [], "threshold": 0.7, "window_days": 90}, "clock": {"measured": False, "source": "state/fund/health.json"}, "stops": {"testnet": {"on": True, "source": "s", "switch": "f", "resting": [], "failed": {}}, "mainnet": {"on": False, "source": "m", "switch": "c", "resting": [], "failed": {}}}},
        "/api/overview": overview,
        "/api/services": services if services is not None else {"loops": [], "tape": {}, "tasks": [], "machine": {"platform": "win32", "python": "3.13"}, "ticks": {}, "child_errors": [], **overview},
        "/api/health": {"bad": [], "lines": [], "blocks": []},
    }


def test_v2_hud_renders_telemetry_in_risk_and_system_for_owner_and_viewer(tmp_path):
    overview = {
        "health": {"bad": []},
        "loops": [],
        "flags": [],
        "notices": [],
        "ops_sentinel": {
            "available": True,
            "status": "CRIT",
            "checked_at_ms": 1_800_000_000_000,
            "alert_count": 2,
            "crit_count": 1,
            "warn_count": 1,
            "error_count": 0,
            "checks": [
                {"check": "agent_expiry", "status": "CRIT", "count": 1},
                {"check": "funding_cap", "status": "WARN", "count": 1},
                {"check": "hip3_oracle", "status": "OK", "count": 0},
                {"check": "ledger_freshness", "status": "OK", "count": 0},
                {"check": "recon", "status": "OK", "count": 0},
            ],
            "alerts": [
                {"check": "agent_expiry", "severity": "CRIT", "subject": "agent1", "message": "HL agent expires in 1.20d"},
                {"check": "funding_cap", "severity": "WARN", "subject": "MOVE", "message": "MOVE funding pinned at -50.00 bp/h"},
            ],
            "errors": [],
        },
        "margin_defense": {
            "available": True,
            "state": "BLACK",
            "coin": "SOL",
            "d_sigma": 1.42,
            "reason": "SOL liq distance 1.42s < 2s",
            "executor_count": 1,
            "executors": [
                {"name": "bn_hl_testnet", "env": "testnet", "state": "BLACK", "coin": "SOL", "d_sigma": 1.42, "pairs_open": 1, "pairs_total": 2, "flags": {"halt": False, "flatten": False, "reduce_only": True}},
            ],
        },
        "data_lake": {
            "available": True,
            "dataset_count": 3,
            "total_files": 12,
            "total_bytes": 5 * 1024 * 1024,
            "total_mb": 5.0,
            "views_created_count": 3,
            "views_skipped_count": 0,
            "hashed_datasets": 3,
            "formats": {"parquet": 2, "csv_gz": 1},
            "datasets": [
                {"name": "funding", "fmt": "parquet", "file_count": 6, "total_bytes": 3 * 1024 * 1024, "hashed": True, "sha12": "deadbeef1234"},
            ],
        },
        "telemetry_spine": {
            "available": True,
            "status": "CRIT",
            "generated_ms": 1_800_000_000_000,
            "age_s": 42.0,
            "stale": False,
            "hashed": True,
            "sha12": "cafe1234babe",
            "hash_verified": True,
            "usdc_usdt_mid": 1.0015,
            "usdc_usdt_basis_bp": 15.0,
            "cap_pin_count": 1,
            "funding_count": 2,
            "basis_count": 2,
            "hip3_market_count": 1,
            "dead_dexes": ["para"],
            "top_funding": {
                "coin": "BTC",
                "hl_bp_h": 45.0,
                "hl_ann_pct": 3942.0,
                "hl_cap_pin": True,
                "cex_venue": "bybit",
                "spread_bp_h": 43.0,
                "spread_ann_pct": 3766.8,
                "cex_bp_h": 2.0,
            },
            "top_basis": {"coin": "ETH", "raw_bp": 20.0, "adjusted_bp": 5.0},
            "top_hip3": {"dex": "xyz", "coin": "xyz:NVDA", "dislocation_bp": 185.0, "oi_usd": 1_200_000.0},
            "error_count": 0,
            "errors": [],
        },
    }
    fx = _base_fx(overview)
    owner = _render_hud(tmp_path, fx, role="owner")
    viewer = _render_hud(tmp_path, fx, role="viewer")

    for html in (owner["risk"], owner["system"], viewer["risk"], viewer["system"]):
        assert 'data-ops-sentinel-hud="1"' in html
        assert 'data-telemetry-spine-tile="1"' in html
        assert "Ops Sentinel &amp; Margin Defense" in html
        assert "Multi-Venue Funding &amp; HIP-3 Spreads" in html
        assert "SENTINEL CRIT" in html
        assert "DEFENSE BLACK" in html
        assert "SPINE CRIT" in html
        assert "1.42σ" in html and "SOL" in html
        assert "3 DS · 12 FILES" in html and "5.0 MiB" in html and "deadbeef1234" in html
        assert "HL agent expires in 1.20d" in html
        assert "+15.0 bp" in html and "1.0015" in html
        assert "CAP PIN" in html and "+43.00 bp/h" in html and "vs bybit" in html
        assert "xyz:NVDA" in html and "+185.0 bp" in html and "$1.20M OI" in html
        assert "cafe1234babe" in html and "Dead DEX: para" in html
        assert "NaN" not in html and "undefined" not in html

    # Viewer pages carry zero controls
    assert "data-act=" not in viewer["risk"]
    assert "data-act=" not in viewer["system"]

    # Missing/stale states degrade cleanly without NaN or broken markup
    missing_ov = {
        "health": {"bad": []}, "loops": [], "flags": [], "notices": [],
        "telemetry_spine": {"available": False, "status": "MISSING", "error": None},
    }
    miss_html = _render_hud(tmp_path, _base_fx(missing_ov), role="viewer")["hudDirect"]
    assert "SPINE MISSING" in miss_html
    assert "No state/telemetry_spine.json yet." in miss_html
    assert "NaN" not in miss_html and "undefined" not in miss_html


def test_v2_hud_escapes_hostile_xss_payloads_with_zero_unsafe_tags_or_handlers(tmp_path):
    xss = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'
    overview = {
        "health": {"bad": []},
        "loops": [],
        "flags": [],
        "notices": [],
        "ops_sentinel": {
            "available": True,
            "status": f"WARN{xss}",
            "checked_at_ms": 1_800_000_000_000,
            "alert_count": 1,
            "crit_count": 0,
            "warn_count": 1,
            "error_count": 1,
            "checks": [{"check": xss, "status": "WARN", "count": 1}],
            "alerts": [{"check": xss, "severity": "WARN", "subject": xss, "message": xss}],
            "errors": [f"javascript:alert(9) {xss}"],
        },
        "margin_defense": {
            "available": True,
            "state": "RED",
            "coin": xss,
            "d_sigma": 2.5,
            "reason": xss,
            "executor_count": 1,
            "executors": [{"name": xss, "env": xss, "state": "RED", "d_sigma": 2.5, "pairs_open": 1, "pairs_total": 1, "flags": {}}],
        },
        "data_lake": {
            "available": True,
            "dataset_count": 1,
            "total_files": 2,
            "total_bytes": 1024,
            "views_created_count": 1,
            "views_skipped_count": 0,
            "hashed_datasets": 1,
            "formats": {xss: 1},
            "datasets": [{"name": xss, "fmt": xss, "file_count": 2, "total_bytes": 1024, "hashed": True, "sha12": xss}],
        },
        "telemetry_spine": {
            "available": True,
            "status": f"WARN{xss}",
            "generated_ms": 1_800_000_000_000,
            "age_s": 1200.0,
            "stale": True,
            "hashed": True,
            "sha12": xss,
            "usdc_usdt_mid": 1.002,
            "usdc_usdt_basis_bp": 20.0,
            "cap_pin_count": 1,
            "hip3_market_count": 1,
            "dead_dexes": [xss],
            "top_funding": {"coin": xss, "hl_bp_h": 46.0, "hl_cap_pin": True, "cex_venue": xss, "spread_bp_h": 18.5, "spread_ann_pct": 162.0},
            "top_hip3": {"dex": xss, "coin": xss, "dislocation_bp": -175.0, "oi_usd": 900000.0},
            "top_basis": {"coin": xss, "raw_bp": 25.0, "adjusted_bp": 5.0},
            "error_count": 1,
            "errors": [f"javascript:alert(7) {xss}"],
        },
    }
    rendered = _render_hud(tmp_path, _base_fx(overview), role="viewer")
    hud_html = rendered["hudDirect"]

    parser = _StrictHtmlChecker()
    parser.feed(hud_html)
    assert "script" not in parser.tags
    assert "img" not in parser.tags
    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"inline event handler {attr} on <{tag}>"
        assert attr != "data-act", "HUD must be strictly read-only"
        assert not (val and "javascript:" in val.lower()), f"javascript: URI in {attr} on <{tag}>"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in hud_html


def test_version_and_sw_shell_are_bumped_together():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    sw_txt = SW_JS.read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw_txt
    assert "intel_workbench" in sw_txt
    assert '<script src="/v2/intel_workbench.js"></script>' in (V2 / "index.html").read_text(encoding="utf-8")


# ------------------------------------------------------------------ 5. v21.7.0 Bloomberg Competitor Workstation (23 verticals + 7 desk layouts + Tuesday Go-Live)
def _write_all_twenty_three_real_snapshots(
    state_dir: Path,
    now_ms: int = 1_795_737_600_000,
    *,
    with_prime_break: bool = False,
    with_tuesday_golive: bool = False,
) -> dict:
    """Build real canonical snapshots using all 23 institutional competitor engines (zero network)."""
    from decimal import Decimal
    from apex import oev_oracle_engine as OEV
    from apex import vol_surface_engine as VOL
    from apex import tca_microstructure as TCA
    from apex import onchain_flow_engine as OCF
    from apex import liq_squeeze_radar as LIQ
    from apex import sql_workbench as SQLW
    from apex import prediction_arb_engine as PRED
    from apex import alpha_combiner_engine as AC
    from apex import regime_detector_engine as REG
    from apex import compliance_surveillance as COMP
    from apex import treasury_yield_engine as TREAS
    from apex import funding_basis_engine as FBAS
    from apex import mm_quoting_engine as MMQ
    from apex import margin_tier_engine as MTIR
    from apex import factor_hedge_engine as FHED
    from apex import venue_sla_engine as VSLA
    from apex import counterparty_credit_engine as CCRED
    from apex import options_hedger_engine as OPHD
    from apex.execution import sor_planner as SOR
    from apex.fund import portfolio_risk_engine as PR
    from apex.fund import multi_exec_orchestrator as MX
    from apex.fund import portfolio_router as PRTR
    from apex.fund import prime_admin_suite as PA
    from apex.app import tenant_entitlements as TE

    state_dir.mkdir(parents=True, exist_ok=True)
    out = {}

    # 1. OEV Oracle Radar
    oev_doc = OEV.build_oev_snapshot(OEV.sample_quotes(now_ms), OEV.sample_positions(), now_ms)
    (state_dir / "oev_oracle.json").write_text(json.dumps(oev_doc), encoding="utf-8")
    out["oev"] = oev_doc

    # 2. Portfolio Multi-Exec & Internal Crossing
    iso = PRTR.PlaneIsolationConfig(
        apex_trading_address=ADDR,
        apex_account_mode="unified",
        intafaced_builder_address="0xabcdefabcdefabcdefabcdefabcdefabcdefabcd",
        intafaced_builder_mode="standard",
    )
    venues = [PRTR.VenueState("hyperliquid", Decimal("250000"), Decimal("50000"), "GREEN", "up")]
    budgets = [
        PRTR.SleeveBudget("prop_mm", Decimal("250000"), Decimal("250000"), Decimal("100000"), Decimal("10"), ("hyperliquid",), "NORMAL"),
        PRTR.SleeveBudget("hedge_fund_core", Decimal("250000"), Decimal("250000"), Decimal("100000"), Decimal("10"), ("hyperliquid",), "NORMAL"),
    ]
    exposures = {
        "prop_mm": MX.SleeveExposure({("hyperliquid", "BTC"): Decimal("0")}, Decimal("0")),
        "hedge_fund_core": MX.SleeveExposure({("hyperliquid", "BTC"): Decimal("0")}, Decimal("0")),
    }
    mm_i = [PRTR.SleeveIntent("mm-1", "prop_mm", "hyperliquid", "BTC", "buy", Decimal("1"), Decimal("50000"), Decimal("50000"), False, "quote")]
    core_i = [PRTR.SleeveIntent("core-1", "hedge_fund_core", "hyperliquid", "BTC", "sell", Decimal("1"), Decimal("50000"), Decimal("50000"), False, "rebal")]
    mx_doc = MX.run_multi_exec_cycle(
        now_ms=now_ms,
        isolation=iso,
        telemetry_snapshot=None,
        venue_states=venues,
        sleeve_budgets=budgets,
        sleeve_exposures=exposures,
        mm_intents=mm_i,
        core_intents=core_i,
        fee_bp_by_venue={"hyperliquid": Decimal("4.5")},
        demo_simulation=True,
    )
    (state_dir / "portfolio_multi_exec.json").write_text(MX.render_snapshot(mx_doc), encoding="utf-8")
    out["multi_exec"] = mx_doc

    # 3. Vol Surface & Dealer GEX
    vol_doc = json.loads(VOL.snapshot_json(VOL._offline_sample()))
    (state_dir / "vol_surface.json").write_text(json.dumps(vol_doc), encoding="utf-8")
    out["vol"] = vol_doc

    # 4. Execution TCA & Markout
    fills = [
        TCA.ExecutionFill(
            "f-1", "o-1", "hyperliquid", "BTC", "prop_mm", "buy",
            Decimal("2"), Decimal("50001"), Decimal("50000"), Decimal("49999"),
            Decimal("-0.25"), True, now_ms - 60_000, now_ms - 61_000,
            {30: Decimal("49960")},
        ),
        TCA.ExecutionFill(
            "f-2", "o-2", "internal_cross", "BTC", "prop_mm", "buy",
            Decimal("1"), Decimal("50000"), Decimal("50000"), Decimal("50000"),
            Decimal("0"), True, now_ms - 50_000, now_ms - 50_500,
            {30: Decimal("50002")}, is_internal_cross=True,
        ),
    ]
    books = [TCA.L2Book("hyperliquid", "BTC", [(Decimal("49999"), Decimal("10"))], [(Decimal("50001"), Decimal("10"))], now_ms)]
    tca_doc = TCA.build_tca_report(fills, books, now_ms=now_ms)
    (state_dir / "tca_report.json").write_text(json.dumps(tca_doc), encoding="utf-8")
    out["tca"] = tca_doc

    # 5. Portfolio Risk VaR/CVaR & 7-Crisis Stress
    accts, rets = PR.offline_sample_inputs()
    risk_doc = PR.build_portfolio_risk_snapshot(accts, rets, now_ms)
    (state_dir / "portfolio_risk.json").write_text(json.dumps(risk_doc), encoding="utf-8")
    out["risk"] = risk_doc

    # 6. On-Chain Flow & Depeg Radar
    oc_doc = OCF.offline_sample_snapshot()
    (state_dir / "onchain_flow.json").write_text(OCF.canonical_json(oc_doc), encoding="utf-8")
    out["onchain"] = oc_doc

    # 7. Licensable SaaS Tenant Entitlements
    theme = TE.WhiteLabelTheme("Alpha Desk", "bloomberg-amber", "#ff9f1c", "#070708", "#101114")
    lics = [
        TE.TenantLicense("alpha-desk", "Alpha Capital", TE.LicenseTier.HEDGE_FUND_ENTERPRISE, "ACTIVE", 20, 12, (), (), ("hyperliquid",), theme),
        TE.TenantLicense("beta-prop", "Beta Prop", TE.LicenseTier.PROP_DESK, "TRIAL", 10, 4, (), (), ("hyperliquid",), theme),
    ]
    te_doc = TE.build_viewer_snapshot(lics, now_ms)
    (state_dir / "tenant_entitlements_snapshot.json").write_text(json.dumps(te_doc), encoding="utf-8")
    out["licensing"] = te_doc

    # 8. Multi-Venue SOR & 5-Algo Planner (Wave 7-8)
    sor_orders = [SOR.ParentOrder("sor-parent-btc", "BTC", "buy", Decimal("4"), algo="IS_MIN")]
    sor_books = [
        SOR.VenueQuoteBook(
            "hyperliquid", "BTC",
            ((Decimal("49999"), Decimal("2")), (Decimal("49980"), Decimal("5"))),
            ((Decimal("50001"), Decimal("2")), (Decimal("50060"), Decimal("5"))),
            now_ms, Decimal("4.5"), Decimal("1"), Decimal("0.001"), Decimal("1"), Decimal("10"),
        ),
        SOR.VenueQuoteBook(
            "binance", "BTC",
            ((Decimal("49998"), Decimal("2")), (Decimal("49975"), Decimal("5"))),
            ((Decimal("50002"), Decimal("2")), (Decimal("50065"), Decimal("5"))),
            now_ms, Decimal("5.0"), Decimal("1"), Decimal("0.001"), Decimal("1"), Decimal("10"),
        ),
        SOR.VenueQuoteBook(
            "intafaced", "BTC",
            ((Decimal("49997"), Decimal("2")), (Decimal("49970"), Decimal("5"))),
            ((Decimal("50003"), Decimal("2")), (Decimal("50070"), Decimal("5"))),
            now_ms, Decimal("7.0"), Decimal("1"), Decimal("0.001"), Decimal("1"), Decimal("10"),
        ),
    ]
    sor_doc = SOR.build_sor_plan(sor_orders, sor_books, now_ms)
    (state_dir / "sor_plan.json").write_text(json.dumps(sor_doc), encoding="utf-8")
    out["sor"] = sor_doc

    # 9. Perp Liquidation-Heatmap & Squeeze Radar (Wave 7-8)
    liq_markets = [
        LIQ.PerpMarketState(
            "BTC", "hyperliquid", Decimal("96000"), Decimal("500000000"), Decimal("800000000"),
            Decimal("-0.0011"), Decimal("-0.0006"), ts_ms=now_ms,
        ),
        LIQ.PerpMarketState(
            "ETH", "binance", Decimal("3500"), Decimal("200000000"), Decimal("300000000"),
            Decimal("0.0010"), Decimal("0.0004"), ts_ms=now_ms,
        ),
    ]
    liq_doc = LIQ.build_liq_squeeze_snapshot(
        liq_markets,
        now_ms,
        gex_by_asset={"BTC": {"gex_regime": "NEGATIVE_GAMMA_ACCEL", "oev_cliff_usd": Decimal("1200000"), "ts_ms": now_ms}},
    )
    (state_dir / "liq_squeeze_radar.json").write_text(json.dumps(liq_doc), encoding="utf-8")
    out["liq_squeeze"] = liq_doc

    # 10. Zero-Trust Read-Only DuckDB SQL Research Lake (Wave 7-8)
    manifest_p = state_dir / "_tmp_catalog_manifest.json"
    manifest_p.write_text(json.dumps({
        "schema": "apex.data_catalog.manifest.v1",
        "datasets": [
            {"name": "hl_funding_rates", "fmt": "parquet", "file_count": 420, "total_bytes": 4_200_000_000, "hive_partitioning": True},
            {"name": "hip3_xyz_ticks", "fmt": "parquet", "file_count": 180, "total_bytes": 1_800_000_000, "hive_partitioning": False},
        ],
        "views_created": [f"v_dataset_{i}" for i in range(1984)],
    }), encoding="utf-8")
    sql_doc = SQLW.build_workbench_snapshot(None, manifest_p, now_ms)
    manifest_p.unlink(missing_ok=True)
    (state_dir / "sql_workbench.json").write_text(json.dumps(sql_doc), encoding="utf-8")
    out["sql_lake"] = sql_doc

    # 11. Prediction-Market Dutch-Book & Event Perp Hedges (Wave 7-8)
    pred_doc = PRED._offline_sample(now_ms)
    (state_dir / "prediction_arb.json").write_text(json.dumps(pred_doc), encoding="utf-8")
    out["predictions"] = pred_doc

    # 12. Fund-Admin HWM NAV & 6-Venue Prime Break Reconciler (Wave 7-8)
    pa_inputs = PA.offline_sample(now_ms)
    if with_prime_break:
        pa_inputs["external_cash"] = list(pa_inputs["external_cash"][:-1]) + [
            PA.BookCash("intafaced", "USDC", Decimal("5000.00")),
        ]
    pa_doc = PA.build_prime_admin_snapshot(**pa_inputs)
    (state_dir / "prime_admin.json").write_text(json.dumps(pa_doc), encoding="utf-8")
    out["prime_admin"] = pa_doc

    # 13. Causal Cross-Sectional Alpha Combiner & DEFCON Allocator (Wave 7-8)
    ac_doc = AC.offline_sample_snapshot()
    (state_dir / "alpha_combiner.json").write_text(json.dumps(ac_doc), encoding="utf-8")
    out["alpha_combiner"] = ac_doc

    # 14–23. Wave 9–11 Institutional Verticals (10 new engines, real canonical snapshots)
    wave9_11 = (
        ("regime", REG, "regime_detector.json"),
        ("compliance", COMP, "compliance_surveillance.json"),
        ("treasury", TREAS, "treasury_yield.json"),
        ("funding_basis", FBAS, "funding_basis.json"),
        ("mm_quoting", MMQ, "mm_quoting.json"),
        ("margin_tier", MTIR, "margin_tier.json"),
        ("factor_hedge", FHED, "factor_hedge.json"),
        ("venue_sla", VSLA, "venue_sla.json"),
        ("counterparty_credit", CCRED, "counterparty_credit.json"),
        ("options_hedger", OPHD, "options_hedger.json"),
    )
    for key, mod, fname in wave9_11:
        fp = state_dir / fname
        assert mod.main(["--offline-sample", "--out", str(fp)]) == 0
        out[key] = json.loads(fp.read_text(encoding="utf-8"))

    if with_tuesday_golive:
        tg_doc = {
            "schema": "apex.tuesday_golive.v1",
            "generated_ms": now_ms,
            "target_date": "2026-12-01",
            "verdict": "HOLD",
            "mainnet_armed": False,
            "headline": f"Tuesday preflight 9/10 green · awaiting owner arming ({ADDR})",
            "checks": [
                {"name": "security_audit", "status": "PASS", "detail": "7/7 PASS"},
                {"name": "lane_guard", "status": "PASS", "detail": "0 mixed files"},
                {"name": "owner_arm_signoff", "status": "WARN", "detail": "Mainnet disarmed awaiting Tuesday sign-off"},
            ],
            "snapshot_sha256": "abcdef123456" + "9" * 52,
        }
        (state_dir / "tuesday_golive.json").write_text(json.dumps(tg_doc), encoding="utf-8")
        out["tuesday_golive"] = tg_doc

    return out


def test_institutional_intel_snapshots_all_twenty_three_real_roundtrip_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "now_utc", lambda: 1_795_737_660.0)

    all_keys = (
        "oev", "multi_exec", "vol", "tca", "risk", "onchain", "licensing",
        "sor", "liq_squeeze", "sql_lake", "predictions", "prime_admin", "alpha_combiner",
        "regime", "compliance", "treasury", "funding_basis", "mm_quoting",
        "margin_tier", "factor_hedge", "venue_sla", "counterparty_credit", "options_hedger",
    )

    # Empty state dir -> every vertical gracefully reports MISSING & present=False
    empty = D.institutional_intel_snapshots(tmp_path / "empty_state")
    assert empty["overall_status"] == "MISSING"
    assert empty["present_count"] == 0 and empty["total_verticals"] == 23
    for key in (*all_keys, "intel_summary", "tuesday_golive"):
        assert empty[key]["status"] == "MISSING"
        assert empty[key]["present"] is False
        assert empty[key]["available"] is False

    # Corrupt JSON, schema mismatch, NaN/Inf/bool & PII tamper fail closed across original + Wave 9–11 + tuesday_golive
    bad_dir = tmp_path / "bad_state"
    bad_dir.mkdir()
    (bad_dir / "oev_oracle.json").write_text("{corrupt", encoding="utf-8")
    (bad_dir / "vol_surface.json").write_text(json.dumps({"schema": "wrong.v99"}), encoding="utf-8")
    (bad_dir / "tca_report.json").write_text(json.dumps({"schema": "apex.tca_report.v1", "now_ms": True, "summary": {"total_is_bp": "NaN", "maker_fill_ratio_pct": "Infinity"}}), encoding="utf-8")
    (bad_dir / "sor_plan.json").write_text("{broken", encoding="utf-8")
    (bad_dir / "regime_detector.json").write_text(json.dumps({
        "schema": "apex.regime_detector.v1",
        "now_ms": True,
        "regime": "INVALID_REGIME",
        "absorption_ratio": "NaN",
        "turbulence_index": "Infinity",
        "recommended_gross_cap_multiplier": False,
        "fail_closed": True,
    }), encoding="utf-8")
    (bad_dir / "compliance_surveillance.json").write_text(json.dumps({
        "schema": "apex.compliance_surveillance.v1",
        "now_ms": 1_795_737_600_000,
        "summary": {"compliance_verdict": "ESCALATE_CRIT", "three_plane_breaches": 2, "wash_alerts": "NaN"},
        "surveillance_alerts": [{"code": f"LEAK {ADDR}", "severity": "CRIT", "symbol": "BTC", "venue": f"ceo@fund.io {tmp_path}/key"}],
    }), encoding="utf-8")
    (bad_dir / "options_hedger.json").write_text(json.dumps({"schema": "wrong.options.v99"}), encoding="utf-8")
    (bad_dir / "tuesday_golive.json").write_text("{broken", encoding="utf-8")
    (bad_dir / "prime_admin.json").write_text(json.dumps({
        "schema": "apex.prime_admin.v1",
        "now_ms": 1_795_737_600_000,
        "signoff_verdict": "HOLD_BREAKS_OPEN",
        "nav_summary": {"ending_fund_net_nav_usd": "NaN", "conservation_holds": False, "series_count": 1},
        "series_ledger": [{"series_id": f"Alice ceo@fund.io {ADDR}", "share_class": "BAD CLASS!", "ending_net_nav_usd": "Infinity"}],
        "reconciliation": {"recon_status": "BREAK_CRIT", "crit_break_count": 1, "warn_break_count": 0, "rows": []},
    }), encoding="utf-8")
    (bad_dir / "alpha_combiner.json").write_text(json.dumps({
        "schema": "apex.alpha_combiner.v1",
        "now_ms": False,
        "defcon_level": "DEFCON_1_EMERGENCY",
        "orthogonality": {"max_abs_corr_before": "NaN", "max_abs_corr_after": "Infinity"},
        "portfolio_metrics": {"defcon_multiplier": "0.00", "flatten_enforced": True},
    }), encoding="utf-8")
    (bad_dir / "sql_workbench.json").write_text(json.dumps({
        "schema": "apex.sql_workbench.v1",
        "generated_ms": 1_795_737_600_000,
        "db_status": "ERROR",
        "db_error": f"Failed opening {tmp_path}/secret/catalog.duckdb for {ADDR}",
        "manifest_status": "INVALID",
    }), encoding="utf-8")
    bad = D.institutional_intel_snapshots(bad_dir)
    bad_dumped = json.dumps(bad, allow_nan=False, ensure_ascii=False)
    assert bad["overall_status"] == "CRIT"
    assert bad["oev"]["status"] == "CRIT" and bad["oev"]["present"] is True and bad["oev"]["available"] is False
    assert bad["vol"]["status"] == "CRIT" and bad["vol"]["present"] is True and bad["vol"]["available"] is False
    assert bad["sor"]["status"] == "CRIT" and bad["sor"]["present"] is True and bad["sor"]["available"] is False
    assert bad["options_hedger"]["status"] == "CRIT" and bad["options_hedger"]["available"] is False
    assert bad["tuesday_golive"]["status"] == "CRIT" and bad["tuesday_golive"]["present"] is True and bad["tuesday_golive"]["available"] is False
    assert bad["regime"]["status"] == "CRIT" and bad["regime"]["regime"] == "UNDETERMINED"
    assert bad["regime"]["absorption_ratio"] is None and bad["regime"]["turbulence_index"] is None
    assert bad["regime"]["recommended_gross_cap_multiplier"] is None
    assert bad["compliance"]["status"] == "CRIT" and bad["compliance"]["three_plane_isolated"] is False and bad["compliance"]["wash_alerts"] == 0
    assert bad["tca"]["available"] is True and bad["tca"]["total_is_bp"] is None and bad["tca"]["maker_fill_ratio_pct"] is None
    assert bad["prime_admin"]["status"] == "CRIT" and bad["prime_admin"]["ending_fund_net_nav_usd"] is None
    assert bad["prime_admin"]["series"][0]["series_id"] == "series_redacted_1"
    assert bad["alpha_combiner"]["status"] == "CRIT" and bad["alpha_combiner"]["max_abs_corr_before"] is None and bad["alpha_combiner"]["max_abs_corr_after"] is None
    assert bad["sql_lake"]["status"] == "CRIT"
    assert "ceo@fund.io" not in bad_dumped and "Alice" not in bad_dumped
    assert ADDR not in bad_dumped and str(tmp_path) not in bad_dumped

    # Explicit cross-platform POSIX + Windows host-path scrubbing verification (runs on both Windows and Linux CI)
    posix_err = (
        "Failed opening /tmp/pytest-of-runner/pytest-1/popen-gw0/secret/catalog.duckdb "
        "and /home/user/.apex/keys.json and /var/run/apex.sock and /etc/passwd "
        "and C:\\Users\\Admin\\Desktop\\secret.key while keeping BTC/USD and #/risk/limits"
    )
    scrubbed = D._safe_telemetry_str(posix_err, 400)
    assert "/tmp/pytest-of-runner" not in scrubbed
    assert "/home/user" not in scrubbed
    assert "/var/run" not in scrubbed
    assert "/etc/passwd" not in scrubbed
    assert "C:\\Users\\Admin" not in scrubbed
    assert "<path>" in scrubbed
    assert "BTC/USD" in scrubbed and "#/risk/limits" in scrubbed
    assert D._safe_telemetry_str("/tmp/pytest-of-runner/work/state/ops_sentinel.json") == "state/ops_sentinel.json"

    # Full 23-vertical canonical roundtrip + tuesday_golive.json
    st = tmp_path / "live_state"
    docs = _write_all_twenty_three_real_snapshots(st, with_prime_break=True, with_tuesday_golive=True)
    isum = {"schema": "apex.intel_summary.v1", "generated_ms": 1_795_737_600_000, "status": "WARN", "headline": f"Cross-vertical desk alert {ADDR}", "alert_count": 5, "snapshot_sha256": "1234567890ab" + "f" * 52}
    (st / "intel_summary.json").write_text(json.dumps(isum), encoding="utf-8")

    viewer_snap = D.institutional_intel_snapshots(st, include_owner_billing=False)
    owner_snap = D.institutional_intel_snapshots(st, include_owner_billing=True)
    dumped_v = json.dumps(viewer_snap, allow_nan=False, ensure_ascii=False)
    dumped_o = json.dumps(owner_snap, allow_nan=False, ensure_ascii=False)

    assert viewer_snap["present_count"] == 23 and viewer_snap["total_verticals"] == 23
    assert viewer_snap["oev"]["available"] is True and viewer_snap["oev"]["assets_monitored"] == 5
    assert viewer_snap["multi_exec"]["available"] is True and viewer_snap["multi_exec"]["three_plane_isolated"] is True
    assert viewer_snap["vol"]["available"] is True and viewer_snap["vol"]["top_asset"] == "BTC"
    assert viewer_snap["tca"]["available"] is True and viewer_snap["tca"]["toxicity_alert"] is True
    assert viewer_snap["risk"]["available"] is True and viewer_snap["risk"]["crises_total"] == 7
    assert viewer_snap["onchain"]["available"] is True and viewer_snap["onchain"]["depeg_alert_count"] >= 1
    assert viewer_snap["intel_summary"]["available"] is True and viewer_snap["intel_summary"]["sha12"] == "1234567890ab"
    assert viewer_snap["tuesday_golive"]["available"] is True and viewer_snap["tuesday_golive"]["verdict"] == "HOLD"
    assert viewer_snap["tuesday_golive"]["checks_pass"] == 2 and viewer_snap["tuesday_golive"]["checks_total"] == 3
    assert viewer_snap["tuesday_golive"]["mainnet_armed"] is False

    # Verify all 6 Wave 7–8 verticals
    assert viewer_snap["sor"]["available"] is True and viewer_snap["sor"]["orders_planned"] == 1
    assert viewer_snap["sor"]["avg_sor_savings_bp"] is not None and viewer_snap["sor"]["avg_sor_savings_bp"] > 0
    assert "IS_MIN" in viewer_snap["sor"]["algo_mix"]
    assert set(viewer_snap["sor"]["venues_used"]) >= {"hyperliquid", "binance"}
    assert viewer_snap["liq_squeeze"]["available"] is True and viewer_snap["liq_squeeze"]["status"] == "CRIT"
    assert viewer_snap["liq_squeeze"]["imminent_squeeze_count"] == 1 and viewer_snap["liq_squeeze"]["long_cascade_count"] == 1
    assert viewer_snap["liq_squeeze"]["top_coin"] == "BTC" and viewer_snap["liq_squeeze"]["top_magnet_px"] is not None
    assert viewer_snap["sql_lake"]["available"] is True and viewer_snap["sql_lake"]["registered_view_count"] == 1984
    assert viewer_snap["sql_lake"]["presets_total"] == 6 and viewer_snap["sql_lake"]["read_only_enforced"] is True
    assert viewer_snap["predictions"]["available"] is True and viewer_snap["predictions"]["actionable_arb_count"] >= 2
    assert viewer_snap["predictions"]["best_net_edge_bp"] > 1000.0 and viewer_snap["predictions"]["resolution_divergence_warnings"] >= 1
    assert viewer_snap["prime_admin"]["available"] is True and viewer_snap["prime_admin"]["signoff_verdict"] == "HOLD_BREAKS_OPEN"
    assert viewer_snap["prime_admin"]["crit_break_count"] == 1 and viewer_snap["prime_admin"]["series_count"] == 3
    assert all(s["series_id"].startswith("series_") for s in viewer_snap["prime_admin"]["series"])
    assert viewer_snap["alpha_combiner"]["available"] is True and viewer_snap["alpha_combiner"]["defcon_level"] == "DEFCON_5_CALM"
    assert viewer_snap["alpha_combiner"]["defcon_multiplier"] == 1.0
    assert viewer_snap["alpha_combiner"]["max_abs_corr_before"] > 0.9
    assert viewer_snap["alpha_combiner"]["max_abs_corr_after"] == 0.0

    # Verify all 10 new Wave 9–11 verticals
    assert viewer_snap["regime"]["available"] is True and viewer_snap["regime"]["regime"] == "CORRELATION_BREAKDOWN_CRISIS"
    assert viewer_snap["regime"]["shock_type"] == "CORRELATION_INVERSION"
    assert viewer_snap["regime"]["recommended_gross_cap_multiplier"] == 0.5
    assert viewer_snap["regime"]["absorption_ratio"] is not None and viewer_snap["regime"]["turbulence_index"] > 5.0

    assert viewer_snap["compliance"]["available"] is True and viewer_snap["compliance"]["verdict"] == "REVIEW_REQUIRED"
    assert viewer_snap["compliance"]["wash_alerts"] == 1 and viewer_snap["compliance"]["three_plane_isolated"] is True

    assert viewer_snap["treasury"]["available"] is True and viewer_snap["treasury"]["liquidity_floor_met"] is True
    assert viewer_snap["treasury"]["blended_net_apy_pct"] > 3.0 and viewer_snap["treasury"]["dry_run_transfer_count"] == 2
    assert viewer_snap["treasury"]["t0_liquid_reserve_pct"] >= 40.0

    assert viewer_snap["funding_basis"]["available"] is True and viewer_snap["funding_basis"]["eligible_count"] == 7
    assert viewer_snap["funding_basis"]["top_carry_net_apr_pct"] > 100.0 and viewer_snap["funding_basis"]["top_breakeven_hours"] is not None
    assert viewer_snap["funding_basis"]["defcon_gross_cap_usd"] == 10000.0

    assert viewer_snap["mm_quoting"]["available"] is True and viewer_snap["mm_quoting"]["toxicity_regime"] == "BENIGN"
    assert viewer_snap["mm_quoting"]["quoted_markets"] == 1 and viewer_snap["mm_quoting"]["three_plane_isolated"] is True
    assert viewer_snap["mm_quoting"]["reduce_only_active"] is False

    assert viewer_snap["margin_tier"]["available"] is True and viewer_snap["margin_tier"]["worst_survival_grade"] == "EMERGENCY_DELEVERAGE"
    assert viewer_snap["margin_tier"]["adl_triggered"] is True and viewer_snap["margin_tier"]["collateral_haircut_count"] == 3
    assert viewer_snap["margin_tier"]["insurance_drawdown_usd"] is not None and viewer_snap["margin_tier"]["insurance_drawdown_usd"] > 0

    assert viewer_snap["factor_hedge"]["available"] is True and viewer_snap["factor_hedge"]["variance_reduction_pct"] > 50.0
    assert viewer_snap["factor_hedge"]["mandate_breach_count"] >= 1 and viewer_snap["factor_hedge"]["factor_var_before_pct"] is not None

    assert viewer_snap["venue_sla"]["available"] is True and viewer_snap["venue_sla"]["healthy_count"] == 1
    assert viewer_snap["venue_sla"]["degraded_or_open_count"] == 2 and viewer_snap["venue_sla"]["global_routing_halt"] is False
    assert viewer_snap["venue_sla"]["top_venue_sla_score"] == 100.0

    assert viewer_snap["counterparty_credit"]["available"] is True and viewer_snap["counterparty_credit"]["solvency_grade"] == "CONCENTRATED"
    assert viewer_snap["counterparty_credit"]["worst_rating"] == "DEFAULT_WATCH"
    assert viewer_snap["counterparty_credit"]["evacuation_alert_count"] == 1 and viewer_snap["counterparty_credit"]["expected_credit_loss_usd"] > 10000.0

    assert viewer_snap["options_hedger"]["available"] is True and viewer_snap["options_hedger"]["short_gamma_convexity_flag"] is True
    assert viewer_snap["options_hedger"]["pin_risk_alert_count"] == 1 and viewer_snap["options_hedger"]["worst_stress_pnl_usd"] < 0
    assert viewer_snap["options_hedger"]["dollar_delta_usd"] is not None and viewer_snap["options_hedger"]["dollar_vega_1vol_usd"] is not None

    # Licensing: viewer sees aggregate tier counts & 14 modules, NO billing or tenant identities; owner sees ARR/MRR
    assert viewer_snap["licensing"]["available"] is True
    assert viewer_snap["licensing"]["billing_visible"] is False
    assert viewer_snap["licensing"]["total_mrr_usd"] is None and viewer_snap["licensing"]["total_arr_usd"] is None
    assert "Alpha Capital" not in dumped_v and "alpha-desk" not in dumped_v
    assert owner_snap["licensing"]["billing_visible"] is True
    assert owner_snap["licensing"]["total_mrr_usd"] == 15000.0 and owner_snap["licensing"]["total_arr_usd"] == 180000.0

    # Zero full 64-hex digests across ALL 23 engines + tuesday_golive + intel_summary, zero raw 0x addresses, zero host paths
    for key, doc in docs.items():
        full_sha = doc.get("snapshot_sha256") or doc.get("content_sha256") or doc.get("plan_sha256")
        assert full_sha not in dumped_v, f"raw 64-hex leaked for {key}"
        assert full_sha not in dumped_o, f"raw 64-hex leaked for {key}"
        assert viewer_snap[key]["sha12"] == full_sha[:12]
    assert docs["sor"]["plans"][0]["order_ref"] not in dumped_v
    assert docs["funding_basis"]["opportunities"][0]["opportunity_id"] not in dumped_v
    assert docs["mm_quoting"]["toxicity"][0]["book_sha256"] not in dumped_v
    assert docs["mm_quoting"]["toxicity"][0]["telemetry_sha256"] not in dumped_v
    assert isum["snapshot_sha256"] not in dumped_v
    assert ADDR not in dumped_v and ADDR not in dumped_o
    assert str(tmp_path) not in dumped_v

    # Unified screener populated with ALL original + 7 new Wave 9–11 categories & sorted by severity
    cats = {r["category"] for r in viewer_snap["screener"]}
    assert {
        "OEV", "SQUEEZE", "DEPEG", "GEX", "PRED", "PRIME", "TCA",
        "REGIME", "COMP", "MARGIN", "CREDIT", "OPT", "SLA", "CARRY",
    } <= cats
    assert any(r["card"] == "sor" and r["category"] == "TCA" for r in viewer_snap["screener"])


def test_intel_workbench_http_rbac_and_pii_redaction(server, root, phones):
    _, _, vtok = phones
    st = root / "state"
    docs = _write_all_twenty_three_real_snapshots(st, with_tuesday_golive=True)
    # Inject hostile email + secret + 0x address inside licensing snapshot to prove viewer safety
    lic_p = st / "tenant_entitlements_snapshot.json"
    lic_raw = json.loads(lic_p.read_text(encoding="utf-8"))
    lic_raw["tenants"][0]["firm_name"] = f"Secret Fund ceo@secretfund.io {ADDR} {FAKE_PRIV}"
    lic_p.write_text(json.dumps(lic_raw), encoding="utf-8")

    code_v, body_v, _ = _req(server, "/api/overview", headers={"X-APEX-Token": vtok})
    assert code_v == 200
    txt_v = body_v.decode("utf-8")
    ov_v = json.loads(txt_v)
    iw_v = ov_v["intel_workbench"]
    assert iw_v["present_count"] == 23 and iw_v["total_verticals"] == 23
    assert iw_v["tuesday_golive"]["available"] is True and iw_v["tuesday_golive"]["verdict"] == "HOLD"
    assert iw_v["licensing"]["billing_visible"] is False
    assert iw_v["licensing"]["total_arr_usd"] is None
    assert "ceo@secretfund.io" not in txt_v
    assert "Secret Fund" not in txt_v
    assert ADDR not in txt_v and FAKE_PRIV not in txt_v
    for doc in docs.values():
        full_sha = doc.get("snapshot_sha256") or doc.get("content_sha256") or doc.get("plan_sha256")
        assert full_sha not in txt_v

    # /api/services stays 403 for viewer and delivers owner billing for owner
    assert _req(server, "/api/services", headers={"X-APEX-Token": vtok})[0] == 403
    code_o, body_o, _ = _req(server, "/api/services", headers={"X-APEX-Token": TOKEN})
    assert code_o == 200
    svc_o = json.loads(body_o)
    assert svc_o["intel_workbench"]["present_count"] == 23
    assert svc_o["intel_workbench"]["licensing"]["billing_visible"] is True
    assert svc_o["intel_workbench"]["licensing"]["total_arr_usd"] == 180000.0


WORKBENCH_VM_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const role = process.argv[5] || "owner";
const el = (id) => ({
  id: id || "", innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
  children: [],
  dataset: {}, style: { setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; } },
  attrs: {},
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  addEventListener(ev, fn) { (this._ls = this._ls || {})[ev] = (this._ls[ev] || []).concat([fn]); },
  appendChild(c) { this.children.push(c); return c; }, focus() {}, scrollIntoView() {},
  showModal() { this.open = true; }, close() { this.open = false; }, remove() {},
});
const els = {};
const docListeners = {};
const docEl = el("html");
const document = {
  documentElement: docEl,
  createElement: (tag) => el(tag),
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || el(s))),
  querySelectorAll: () => [],
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  body: el("body"), hidden: false, activeElement: null, title: "",
};
const store = {};
const loc = { hash: "#/risk/limits", hostname: "127.0.0.1" };
const ctx = {
  document, window: { addEventListener() {}, location: loc }, location: loc, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Set, Map, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.window.document = document;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
vm.runInContext(fs.readFileSync(process.argv[3], "utf8") + "\n;globalThis.__T = { DATA, UI, PAGES, cmdItems, cmdFilter, cmdRun, cmdOpen, CMD, applyTheme, setDeskLayout, intelWorkbenchHtml };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };
T.UI.money = "testnet";

// Render risk & system pages with full 23-vertical ALL layout
const riskHtml = T.PAGES.risk.render({ sec: "risk", tab: "limits" });
const systemHtml = T.PAGES.system.render({ sec: "system", tab: "status" });

// Switch all 7 desk layouts & verify persistence
T.setDeskLayout("TRADING");
const tradingHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
const persistedTrading = store["apex2.deskLayout"];
T.setDeskLayout("QUANT_ADMIN");
const quantHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.setDeskLayout("OPTIONS_MM");
const optionsMmHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.setDeskLayout("TREASURY_CREDIT");
const treasuryCreditHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.setDeskLayout("ALL");

// Filter screener across original & new Wave 9–11 verticals
const filterHtml = (cat) => {
  T.UI.intelFilter = cat;
  const h = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
  T.UI.intelFilter = "ALL";
  return h;
};
const oevFilteredHtml = filterHtml("OEV");
const hip3FilteredHtml = filterHtml("HIP-3");
const squeezeFilteredHtml = filterHtml("SQUEEZE");
const predFilteredHtml = filterHtml("PRED");
const primeFilteredHtml = filterHtml("PRIME");
const regimeFilteredHtml = filterHtml("REGIME");
const compFilteredHtml = filterHtml("COMP");
const marginFilteredHtml = filterHtml("MARGIN");
const creditFilteredHtml = filterHtml("CREDIT");
const optFilteredHtml = filterHtml("OPT");
const slaFilteredHtml = filterHtml("SLA");
const carryFilteredHtml = filterHtml("CARRY");

// Test ':' hotkey opens #cmdk
const kdFns = docListeners.keydown || [];
let prevented = false;
for (const fn of kdFns) fn({ key: ":", target: document.body, ctrlKey: false, metaKey: false, altKey: false, preventDefault() { prevented = true; } });
const openedByColon = !!document.querySelector("#cmdk").open;

// Test Bloomberg mnemonic search & all 7 layout / theme commands
const queryTop = (q) => {
  document.querySelector("#cmdk-input").value = q;
  T.CMD.sel = 0;
  T.cmdFilter();
  return T.CMD.items[0] || null;
};
const topOev = queryTop("OEV");
const topSor = queryTop("SOR");
const topLiq = queryTop("LIQ");
const topSqueeze = queryTop("SQUEEZE");
const topSql = queryTop("SQL");
const topLake = queryTop("LAKE");
const topPred = queryTop("PRED");
const topPoly = queryTop("POLY");
const topPrime = queryTop("PRIME");
const topNav = queryTop("NAV");
const topAlpha = queryTop("ALPHA");
const topOrtho = queryTop("ORTHO");
const topRegime = queryTop("REGIME");
const topComp = queryTop("COMP");
const topYield = queryTop("YIELD");
const topCarry = queryTop("CARRY");
const topMm = queryTop("MM");
const topMargin = queryTop("MARGIN");
const topHedge = queryTop("HEDGE");
const topSla = queryTop("SLA");
const topCredit = queryTop("CREDIT");
const topOpt = queryTop("OPT");
const topLayoutAll = queryTop("LAYOUT ALL");
const topLayoutTrading = queryTop("LAYOUT TRADING");
const topLayoutRisk = queryTop("LAYOUT RISK");
const topLayoutArb = queryTop("LAYOUT ARB");
const topLayoutQuant = queryTop("LAYOUT QUANT");
const topLayoutOptions = queryTop("LAYOUT OPTIONS");
const topLayoutTreasury = queryTop("LAYOUT TREASURY");
const topGex = queryTop("GEX");
const topTca = queryTop("TCA");
const topDepeg = queryTop("DEPEG");
const topVar = queryTop("VAR");
const topCross = queryTop("CROSS");
const topHip3 = queryTop("HIP3");
const topLic = queryTop("LIC");
const topWar = queryTop("WAR");
const topSim = queryTop("SIM");
const topVenues = queryTop("VENUES");
const topData = queryTop("DATA");
const topAdmin = queryTop("ADMIN");
const topAmber = queryTop("AMBER");
const topSym = queryTop("xyz:XYZ100");
if (topAmber) T.cmdRun(topAmber);
const themeAfterAmber = docEl.getAttribute("data-theme");
const persistedTheme = store["apex2.themeId"];
if (topLayoutOptions) T.cmdRun(topLayoutOptions);
const layoutAfterCmd = T.UI.deskLayout;
const persistedLayoutCmd = store["apex2.deskLayout"];
// Focusing a card hidden in OPTIONS_MM (counterparty_credit) auto-expands to ALL
if (topCredit) T.cmdRun(topCredit);
const layoutAfterAutoExpand = T.UI.deskLayout;

process.stdout.write(JSON.stringify({
  version: ctx.window.ApexIntelWorkbench.version,
  riskHtml,
  systemHtml,
  tradingHtml,
  quantHtml,
  optionsMmHtml,
  treasuryCreditHtml,
  persistedTrading,
  oevFilteredHtml,
  hip3FilteredHtml,
  squeezeFilteredHtml,
  predFilteredHtml,
  primeFilteredHtml,
  regimeFilteredHtml,
  compFilteredHtml,
  marginFilteredHtml,
  creditFilteredHtml,
  optFilteredHtml,
  slaFilteredHtml,
  carryFilteredHtml,
  openedByColon,
  prevented,
  topOev,
  topSor,
  topLiq,
  topSqueeze,
  topSql,
  topLake,
  topPred,
  topPoly,
  topPrime,
  topNav,
  topAlpha,
  topOrtho,
  topRegime,
  topComp,
  topYield,
  topCarry,
  topMm,
  topMargin,
  topHedge,
  topSla,
  topCredit,
  topOpt,
  topLayoutAll,
  topLayoutTrading,
  topLayoutRisk,
  topLayoutArb,
  topLayoutQuant,
  topLayoutOptions,
  topLayoutTreasury,
  topGex,
  topTca,
  topDepeg,
  topVar,
  topCross,
  topHip3,
  topLic,
  topWar,
  topSim,
  topVenues,
  topData,
  topAdmin,
  topAmber,
  topSym,
  themeAfterAmber,
  persistedTheme,
  layoutAfterCmd,
  persistedLayoutCmd,
  layoutAfterAutoExpand,
}));
"""


def test_intel_workbench_node_vm_render_mnemonics_theme_and_xss(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    st = tmp_path / "vm_state"
    _write_all_twenty_three_real_snapshots(st, with_prime_break=True, with_tuesday_golive=True)
    iw_viewer = D.institutional_intel_snapshots(st, include_owner_billing=False)
    iw_owner = D.institutional_intel_snapshots(st, include_owner_billing=True)
    spine = {
        "available": True, "status": "CRIT", "usdc_usdt_mid": 1.001, "usdc_usdt_basis_bp": 10.0,
        "cap_pin_count": 1, "hip3_market_count": 1, "dead_dexes": [], "error_count": 0, "errors": [],
        "top_hip3": {"dex": "xyz", "coin": "xyz:NVDA", "dislocation_bp": 185.0, "oi_usd": 1_200_000.0},
        "hip3_highlights": [{"dex": "xyz", "coin": "xyz:NVDA", "dislocation_bp": 185.0, "oi_usd": 1_200_000.0}],
        "top_funding": {"coin": "BTC", "hl_bp_h": 45.0, "hl_cap_pin": True, "cex_venue": "bybit", "spread_bp_h": 43.0},
        "funding_highlights": [{"coin": "BTC", "hl_bp_h": 45.0, "hl_cap_pin": True, "cex_venue": "bybit", "spread_bp_h": 43.0}],
    }
    ov_v = {"health": {"bad": []}, "loops": [], "flags": [], "notices": [], "telemetry_spine": spine, "intel_workbench": iw_viewer}
    svc_o = {"loops": [], "tape": {}, "tasks": [], "machine": {"platform": "win32", "python": "3.13"}, "ticks": {}, "child_errors": [], "telemetry_spine": spine, "intel_workbench": iw_owner}

    h_path = tmp_path / "wb_vm.js"
    h_path.write_text(WORKBENCH_VM_HARNESS, encoding="utf-8")

    def _run_role(role: str) -> dict:
        fx = _base_fx(ov_v, svc_o if role == "owner" else ov_v)
        f_path = tmp_path / f"wb_fx_{role}.json"
        f_path.write_text(json.dumps(fx), encoding="utf-8")
        r = subprocess.run(
            [node, str(h_path), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(f_path), role],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    owner = _run_role("owner")
    viewer = _run_role("viewer")

    assert owner["version"] == "26.10.2"
    assert owner["openedByColon"] is True and owner["prevented"] is True
    assert owner["themeAfterAmber"] == "bloomberg-amber"
    assert owner["persistedTheme"] == '"bloomberg-amber"'
    assert owner["persistedTrading"] == '"TRADING"'
    assert owner["layoutAfterCmd"] == "OPTIONS_MM"
    assert owner["persistedLayoutCmd"] == '"OPTIONS_MM"'
    assert owner["layoutAfterAutoExpand"] == "ALL"

    # Verify ALL Bloomberg mnemonics (13 original + 10 new Wave 9–11 + 7 desk layouts)
    assert owner["topOev"]["focusSel"] == '[data-intel-card="oev"]'
    assert owner["topSor"]["focusSel"] == '[data-intel-card="sor"]'
    assert owner["topLiq"]["focusSel"] == '[data-intel-card="liq_squeeze"]'
    assert owner["topSqueeze"]["focusSel"] == '[data-intel-card="liq_squeeze"]'
    assert owner["topSql"]["focusSel"] == '[data-intel-card="sql_lake"]'
    assert owner["topLake"]["focusSel"] == '[data-intel-card="sql_lake"]'
    assert owner["topPred"]["focusSel"] == '[data-intel-card="predictions"]'
    assert owner["topPoly"]["focusSel"] == '[data-intel-card="predictions"]'
    assert owner["topPrime"]["focusSel"] == '[data-intel-card="prime_admin"]'
    assert owner["topNav"]["focusSel"] == '[data-intel-card="prime_admin"]'
    assert owner["topAlpha"]["focusSel"] == '[data-intel-card="alpha_combiner"]'
    assert owner["topOrtho"]["focusSel"] == '[data-intel-card="alpha_combiner"]'
    assert owner["topRegime"]["focusSel"] == '[data-intel-card="regime"]'
    assert owner["topComp"]["focusSel"] == '[data-intel-card="compliance"]'
    assert owner["topYield"]["focusSel"] == '[data-intel-card="treasury"]'
    assert owner["topCarry"]["focusSel"] == '[data-intel-card="funding_basis"]'
    assert owner["topMm"]["focusSel"] == '[data-intel-card="mm_quoting"]'
    assert owner["topMargin"]["focusSel"] == '[data-intel-card="margin_tier"]'
    assert owner["topHedge"]["focusSel"] == '[data-intel-card="factor_hedge"]'
    assert owner["topSla"]["focusSel"] == '[data-intel-card="venue_sla"]'
    assert owner["topCredit"]["focusSel"] == '[data-intel-card="counterparty_credit"]'
    assert owner["topOpt"]["focusSel"] == '[data-intel-card="options_hedger"]'
    assert owner["topLayoutAll"]["deskLayout"] == "ALL"
    assert owner["topLayoutTrading"]["deskLayout"] == "TRADING"
    assert owner["topLayoutRisk"]["deskLayout"] == "RISK_WAR"
    assert owner["topLayoutArb"]["deskLayout"] == "ARB_OEV"
    assert owner["topLayoutQuant"]["deskLayout"] == "QUANT_ADMIN"
    assert owner["topLayoutOptions"]["deskLayout"] == "OPTIONS_MM"
    assert owner["topLayoutTreasury"]["deskLayout"] == "TREASURY_CREDIT"
    assert owner["topGex"]["focusSel"] == '[data-intel-card="vol"]'
    assert owner["topTca"]["focusSel"] == '[data-intel-card="tca"]'
    assert owner["topDepeg"]["focusSel"] == '[data-intel-card="onchain"]'
    assert owner["topVar"]["focusSel"] == '[data-intel-card="risk"]'
    assert owner["topCross"]["focusSel"] == '[data-intel-card="multi_exec"]'
    assert owner["topHip3"]["focusSel"] == '[data-telemetry-spine-tile="1"]'
    assert owner["topLic"]["go"] == "#/treasury/licensing"
    assert owner["topWar"]["go"] == "#/risk/warroom"
    assert owner["topSim"]["go"] == "#/strategies/studio"
    assert owner["topVenues"]["go"] == "#/treasury/venues"
    assert owner["topData"]["go"] == "#/system/status"
    assert owner["topAdmin"]["go"] == "#/admin"
    assert viewer["topAdmin"] is None or viewer["topAdmin"].get("go") != "#/admin"  # ADMIN hidden for viewer!
    assert owner["topSym"]["go"] == "#/coin/xyz%3AXYZ100"

    all_23 = (
        "oev", "multi_exec", "sor", "liq_squeeze", "vol", "risk", "tca",
        "onchain", "predictions", "sql_lake", "alpha_combiner", "prime_admin", "licensing",
        "regime", "compliance", "treasury", "funding_basis", "mm_quoting",
        "margin_tier", "factor_hedge", "venue_sla", "counterparty_credit", "options_hedger",
    )
    # All 23 vertical cards + Tuesday Go-Live Banner + 7-preset layout bar + screener rendered for both roles
    for html in (owner["riskHtml"], owner["systemHtml"], viewer["riskHtml"], viewer["systemHtml"]):
        assert 'data-intel-workbench="1"' in html
        assert 'data-tuesday-golive="1"' in html
        assert 'data-intel-layout-bar="1"' in html
        assert 'data-intel-screener="1"' in html
        assert "23/23 LIVE" in html
        assert "Tuesday Go-Live Readiness" in html
        assert "2/3 CHECKS PASS" in html
        assert "MAINNET DISARMED" in html
        for card in all_23:
            assert f'data-intel-card="{card}"' in html
        assert "3-PLANE ISOLATED" in html
        assert "OWNER_ONLY 403" in html
        assert "TOXICITY ALERT" in html
        assert "READ-ONLY LOCKED" in html
        assert "1,984" in html
        assert "0.999 → 0.000" in html
        assert "HOLD_BREAKS_OPEN" in html
        assert "CORRELATION_BREAKDOWN_CRISIS" in html
        assert "REVIEW_REQUIRED" in html
        assert "DEFCON FLOOR MET" in html
        assert "EMERGENCY_DELEVERAGE" in html
        assert "SHORT-GAMMA CONVEXITY" in html
        assert "NaN" not in html and "undefined" not in html

    # Saved multi-pane layouts render exact expected 6-card subsets across original + 2 new presets
    trading_cards = {"multi_exec", "sor", "tca", "liq_squeeze", "alpha_combiner", "vol"}
    assert 'data-desk-layout="TRADING"' in owner["tradingHtml"]
    for card in all_23:
        assert (f'data-intel-card="{card}"' in owner["tradingHtml"]) is (card in trading_cards)
    quant_cards = {"sql_lake", "alpha_combiner", "prime_admin", "licensing", "tca", "risk"}
    assert 'data-desk-layout="QUANT_ADMIN"' in owner["quantHtml"]
    for card in all_23:
        assert (f'data-intel-card="{card}"' in owner["quantHtml"]) is (card in quant_cards)
    options_mm_cards = {"vol", "options_hedger", "mm_quoting", "funding_basis", "sor", "tca"}
    assert 'data-desk-layout="OPTIONS_MM"' in owner["optionsMmHtml"]
    for card in all_23:
        assert (f'data-intel-card="{card}"' in owner["optionsMmHtml"]) is (card in options_mm_cards)
    treasury_credit_cards = {"treasury", "counterparty_credit", "margin_tier", "compliance", "venue_sla", "prime_admin"}
    assert 'data-desk-layout="TREASURY_CREDIT"' in owner["treasuryCreditHtml"]
    for card in all_23:
        assert (f'data-intel-card="{card}"' in owner["treasuryCreditHtml"]) is (card in treasury_credit_cards)

    # Owner sees ARR/MRR, viewer sees masked 403 badge & zero data-act controls
    assert "$180.0k ARR" in owner["systemHtml"]
    assert "$180.0k ARR" not in viewer["riskHtml"] and "$180.0k ARR" not in viewer["systemHtml"]
    assert "Owner-only · 403 locked" in viewer["riskHtml"]
    assert "data-act=" not in viewer["riskHtml"] and "data-act=" not in viewer["systemHtml"]

    # Screener filter chips narrow rows accurately across all 17 chips
    all_chips = (
        "ALL", "OEV", "HIP-3", "SQUEEZE", "DEPEG", "GEX", "CRISIS", "PRED", "PRIME", "TCA",
        "REGIME", "COMP", "MARGIN", "CREDIT", "OPT", "SLA", "CARRY",
    )
    for chip in all_chips:
        assert f'data-intel-filter="{chip}"' in owner["riskHtml"]
    assert 'data-active-filter="OEV"' in owner["oevFilteredHtml"]
    assert "xyz:NVDA" not in owner["oevFilteredHtml"]
    assert 'data-active-filter="HIP-3"' in owner["hip3FilteredHtml"]
    assert "xyz:NVDA" in owner["hip3FilteredHtml"]
    assert 'data-active-filter="SQUEEZE"' in owner["squeezeFilteredHtml"]
    assert "SHORT_SQUEEZE_IMMINENT" in owner["squeezeFilteredHtml"]
    assert 'data-active-filter="PRED"' in owner["predFilteredHtml"]
    assert "sample-policy" in owner["predFilteredHtml"]
    assert 'data-active-filter="PRIME"' in owner["primeFilteredHtml"]
    assert "intafaced USDC" in owner["primeFilteredHtml"]
    assert 'data-active-filter="REGIME"' in owner["regimeFilteredHtml"]
    assert "CORRELATION_BREAKDOWN_CRISIS" in owner["regimeFilteredHtml"]
    assert 'data-active-filter="COMP"' in owner["compFilteredHtml"]
    assert "WASH_TRADE_ALERT" in owner["compFilteredHtml"]
    assert 'data-active-filter="MARGIN"' in owner["marginFilteredHtml"]
    assert "EMERGENCY_DELEVERAGE" in owner["marginFilteredHtml"]
    assert 'data-active-filter="CREDIT"' in owner["creditFilteredHtml"]
    assert "Sample stressed CEX" in owner["creditFilteredHtml"]
    assert 'data-active-filter="OPT"' in owner["optFilteredHtml"]
    assert "HIGH_PIN_RISK" in owner["optFilteredHtml"]
    assert 'data-active-filter="SLA"' in owner["slaFilteredHtml"]
    assert "SLA state" in owner["slaFilteredHtml"]
    assert 'data-active-filter="CARRY"' in owner["carryFilteredHtml"]
    assert "CALENDAR_BASIS" in owner["carryFilteredHtml"]

    # Strict XSS audit on rendered workbench HTML with hostile payloads across ALL 23 verticals + tuesday_golive
    xss = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'
    dirty_iw = {
        "overall_status": f"CRIT{xss}",
        "present_count": 23,
        "total_verticals": 23,
        "oev": {"available": True, "present": True, "status": "CRIT", "assets_monitored": 1, "max_dispersion_bp": 99.0, "crit_count": 1, "warn_count": 0, "cliff_20pct_bonus_usd": 1000.0, "top_oev_ev_usd": 50.0, "highlights": [{"asset": xss, "severity": "CRIT", "dispersion_bp": 99.0}], "sha12": xss},
        "multi_exec": {"available": True, "present": True, "status": "OK", "three_plane_isolated": True, "crossing_efficiency_pct": 50.0, "estimated_fee_savings_usd": 12.0, "accepted_intent_count": 2, "rejected_count": 0, "active_sleeves": [xss], "sha12": xss},
        "sor": {"available": True, "present": True, "status": "OK", "orders_planned": 1, "unfilled_order_count": 0, "avg_sor_savings_bp": 3.5, "total_sor_savings_usd": 45.0, "avg_all_in_cost_bp": 4.2, "algo_mix": {xss: 1}, "venues_used": [xss], "sha12": xss},
        "liq_squeeze": {"available": True, "present": True, "status": "CRIT", "top_coin": xss, "top_regime": xss, "top_score": 88.0, "top_magnet_px": 100800.0, "total_liq_within_5pct_usd": 500000000.0, "imminent_squeeze_count": 1, "long_cascade_count": 0, "highlights": [{"coin": xss, "regime": "SHORT_SQUEEZE_IMMINENT", "max_score": 88.0}], "sha12": xss},
        "vol": {"available": True, "present": True, "status": "WARN", "regime": xss, "top_asset": xss, "total_net_gex_usd": -1000.0, "zero_gamma_flip_px": 95.0, "rr25_vol_pts": -4.0, "vrp_vol_pts": 3.0, "sha12": xss},
        "risk": {"available": True, "present": True, "status": "CRIT", "risk_grade": "D", "var_99_pct": 4.2, "cvar_99_pct": 6.8, "survived_crises_count": 5, "crises_total": 7, "liquidation_vulnerable_venues": [xss], "independent_margin_trap_count": 1, "sha12": xss},
        "tca": {"available": True, "present": True, "status": "CRIT", "toxicity_alert": True, "fill_count": 3, "total_is_bp": 16.0, "maker_fill_ratio_pct": 66.7, "avg_markout_30s_bp": -8.5, "internal_cross_savings_usd": 15.0, "sha12": xss},
        "onchain": {"available": True, "present": True, "status": "CRIT", "depeg_alert_count": 1, "max_recommended_haircut_pct": 12.0, "bank_run_alert_count": 1, "utilization_crunch_count": 1, "top_accumulated_asset": xss, "top_distributed_asset": xss, "sha12": xss},
        "predictions": {"available": True, "present": True, "status": "WARN", "markets_monitored": 2, "actionable_arb_count": 2, "dutch_book_count": 1, "cross_venue_count": 1, "event_hedge_count": 1, "best_net_edge_bp": 900.0, "resolution_divergence_warnings": 1, "max_event_tail_shock_usd": 500.0, "top_opps": [{"event_group": xss, "net_edge_bp": 900.0, "resolution_divergence_risk": True, "advisory_only": False}], "sha12": xss},
        "sql_lake": {"available": True, "present": True, "status": "OK", "db_status": xss, "read_only_enforced": True, "registered_view_count": 1984, "presets_available": 6, "presets_total": 6, "total_mb": 15927.6, "total_files": 28025, "dataset_count": 40, "presets": [{"id": xss, "available": True}], "sha12": xss},
        "alpha_combiner": {"available": True, "present": True, "status": "OK", "defcon_level": xss, "defcon_multiplier": 1.0, "signal_count": 7, "max_abs_corr_before": 0.99, "max_abs_corr_after": 0.0, "gross_leverage": 0.25, "net_exposure": 0.04, "one_way_turnover": 0.07, "estimated_turnover_cost_bp": 1.5, "top_weights": [{"asset": xss, "weight_pct": 4.5}], "sha12": xss},
        "prime_admin": {"available": True, "present": True, "status": "WARN", "signoff_verdict": xss, "recon_status": xss, "conservation_holds": True, "ending_fund_net_nav_usd": 45000000.0, "total_mgmt_fees_usd": 35000.0, "total_perf_fees_usd": 29000.0, "crit_break_count": 0, "warn_break_count": 1, "series_count": 1, "venues": [xss], "series": [{"series_id": xss, "underwater": False}], "sha12": xss},
        "licensing": {"available": True, "present": True, "status": "OK", "active_tenants": 1, "trial_tenants": 1, "licensable_modules_count": 14, "isolation_badge": xss, "tier_counts": {xss: 1}, "billing_visible": True, "total_mrr_usd": 9999.0, "total_arr_usd": 119988.0, "sha12": xss},
        "regime": {"available": True, "present": True, "status": "CRIT", "regime": xss, "shock_type": xss, "absorption_ratio": 0.88, "turbulence_index": 9.5, "recommended_gross_cap_multiplier": 0.25, "triggers": [xss], "sha12": xss},
        "compliance": {"available": True, "present": True, "status": "WARN", "verdict": xss, "wash_alerts": 1, "spoofing_alerts": 0, "settlement_alerts": 0, "blocked_openings": 1, "three_plane_isolated": True, "alerts": [{"code": xss, "severity": "WARN", "symbol": xss}], "sha12": xss},
        "treasury": {"available": True, "present": True, "status": "WARN", "defcon_level": xss, "liquidity_floor_met": True, "blended_net_apy_pct": 4.2, "t0_liquid_reserve_pct": 45.0, "min_t0_reserve_pct": 40.0, "dry_run_transfer_count": 2, "annual_yield_pickup_usd": 25000.0, "stressed_venues": [xss], "sha12": xss},
        "funding_basis": {"available": True, "present": True, "status": "OK", "defcon": xss, "top_symbol": xss, "top_archetype": xss, "top_carry_net_apr_pct": 45.0, "top_breakeven_hours": 12.0, "eligible_count": 3, "opportunity_count": 5, "defcon_gross_cap_usd": 10000.0, "top_opps": [{"symbol": xss, "net_apr_pct": 45.0, "eligible": True}], "sha12": xss},
        "mm_quoting": {"available": True, "present": True, "status": "WARN", "toxicity_regime": xss, "three_plane_isolated": True, "reduce_only_active": True, "quoted_markets": 1, "market_count": 2, "net_edge_bps": 1.2, "max_vpin_score": 0.4, "pulled_sides_count": 1, "markets": [{"symbol": xss, "venue": xss}], "sha12": xss},
        "margin_tier": {"available": True, "present": True, "status": "CRIT", "symbol": xss, "worst_survival_grade": xss, "adl_triggered": True, "insurance_drawdown_usd": 5000000.0, "collateral_haircut_count": 2, "tier_count": 5, "collateral_haircuts": [{"asset": xss, "status": "WARN", "total_haircut_pct": 5.0}], "sha12": xss},
        "factor_hedge": {"available": True, "present": True, "status": "WARN", "defcon_level": xss, "factor_bounds_met": False, "factor_var_before_pct": 90.0, "factor_var_after_pct": 30.0, "variance_reduction_pct": 66.7, "mandate_breach_count": 2, "hedge_trade_count": 1, "estimated_hedge_cost_usd": 25.0, "top_factors": [{"factor": xss, "beta": 1.5}], "sha12": xss},
        "venue_sla": {"available": True, "present": True, "status": "CRIT", "global_routing_halt": True, "healthy_count": 1, "degraded_or_open_count": 2, "circuit_open_count": 1, "reduce_only_count": 1, "top_venue": xss, "top_venue_sla_score": 95.0, "venues": [{"venue": xss, "score": 40.0, "state": "CIRCUIT_OPEN"}], "sha12": xss},
        "counterparty_credit": {"available": True, "present": True, "status": "CRIT", "solvency_grade": xss, "worst_rating": xss, "evacuation_alert_count": 1, "expected_credit_loss_usd": 10000.0, "counterparties": [{"venue": xss, "credit_rating": xss}], "sha12": xss},
        "options_hedger": {"available": True, "present": True, "status": "CRIT", "defcon": xss, "short_gamma_convexity_flag": True, "pin_risk_alert_count": 1, "high_pin_risk_count": 1, "dollar_delta_usd": -50000.0, "dollar_gamma_1pct_usd": -20000.0, "dollar_vega_1vol_usd": -500.0, "worst_stress_pnl_usd": -100000.0, "hedge_order_count": 2, "underlyings": [{"underlying": xss, "dollar_delta_usd": -50000.0}], "sha12": xss},
        "intel_summary": {"available": True, "present": True, "status": "WARN", "headline": f"javascript:alert(9) {xss}", "sha12": xss},
        "tuesday_golive": {"available": True, "present": True, "status": "WARN", "verdict": xss, "headline": f"javascript:alert(7) {xss}", "target_date": xss, "mainnet_armed": False, "checks_total": 3, "checks_pass": 2, "checks_fail": 0, "blockers": [xss], "sha12": xss},
        "screener": [{"category": "OPT", "severity": "CRIT", "subject": xss, "metric_bp": 90.0, "metric_label": xss, "detail": f"javascript:alert(8) {xss}", "card": "options_hedger"}],
    }
    dirty_fx = _base_fx({"health": {"bad": []}, "loops": [], "flags": [], "notices": [], "intel_workbench": dirty_iw})
    dirty_p = tmp_path / "wb_dirty.json"
    dirty_p.write_text(json.dumps(dirty_fx), encoding="utf-8")
    r_dirty = subprocess.run(
        [node, str(h_path), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(dirty_p), "viewer"],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert r_dirty.returncode == 0, r_dirty.stderr
    dirty_html = json.loads(r_dirty.stdout)["riskHtml"]

    parser = _StrictHtmlChecker()
    parser.feed(dirty_html)
    assert "script" not in parser.tags
    assert "img" not in parser.tags
    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"inline event handler {attr} on <{tag}>"
        assert attr != "data-act", "viewer workbench must be strictly read-only"
        assert not (val and "javascript:" in val.lower()), f"javascript: URI in {attr} on <{tag}>"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in dirty_html
    assert "119,988" not in dirty_html and "120.0k" not in dirty_html  # viewer billing masked even if passed!
