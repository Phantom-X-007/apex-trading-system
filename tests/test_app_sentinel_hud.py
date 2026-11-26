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

    # ops_telemetry() bundles all 4 snapshots cleanly
    bundle = D.ops_telemetry()
    assert set(bundle.keys()) == {"ops_sentinel", "margin_defense", "data_lake", "telemetry_spine"}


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
    assert V.VERSION == "21.4.0"
    assert V.SHELL == "apex-shell-v21-4"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
