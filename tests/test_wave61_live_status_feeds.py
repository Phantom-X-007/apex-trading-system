"""Wave 61 B8 (Lane B): the read-only GET /api/live/* status feeds of the Control Center's Live stack panel (PR #529 payload shapes).

Each feed fails closed: a missing, stale, corrupt, tampered or future-dated source is UNKNOWN with its age, and an UNKNOWN answer never
carries the keys the panel would draw green. A team link gets the same answer less owner_detail, with addresses masked; a licensed
(TERMINAL) link is refused; every answer is Cache-Control: no-store. The reader module loads no trading code at import."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import server as S
from apex.live import live_status_feeds as F
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADDR = "0x" + "ab12" * 10
NOW = 1_800_000_000.0
LIVE_ROUTES = ("/api/live/mt5_bridge", "/api/live/fleet_reconcile", "/api/live/carry_runner", "/api/live/kernels")


def _keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from _keys(v)


def _write(path: Path, doc, mtime: float = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture(autouse=True)
def _no_env_dirs(monkeypatch):
    monkeypatch.delenv(F.MT5_DIR_ENV, raising=False)
    monkeypatch.delenv(F.FLEET_DIR_ENV, raising=False)


# ------------------------------------------------------------------------------------------------ MT5 bridge
def _heartbeat(**over):
    hb = {"trade_mode": "REAL", "margin_mode": "HEDGING", "connected": True, "global_halt": False, "equity": 1234.5,
          "balance": 1200.25, "free_margin": 900.0, "positions": [{"comment": "a"}]}
    hb.update(over)
    return hb


def test_mt5_missing_bridge_is_unknown_with_the_deadman_tripped(tmp_path):
    out = F.mt5_bridge(tmp_path, env={}, now=NOW)
    assert out["status"] == "UNKNOWN" and out["reason"] == "HEARTBEAT_MISSING"
    assert out["deadman_tripped"] is True and out["deadman_ok"] is False and out["openings_blocked"] is True
    assert out["armed"] is None and out["connected"] is None and "owner_detail" not in out


def test_mt5_fresh_heartbeat_is_ok_and_stale_corrupt_nan_or_future_is_unknown(tmp_path):
    d = tmp_path / "bridge"
    hb = _write(d / "heartbeat.json", _heartbeat(), mtime=NOW - 1.0)
    out = F.mt5_bridge(tmp_path, env={F.MT5_DIR_ENV: str(d)}, now=NOW)
    assert out["status"] == "OK" and out["connected"] is True and out["deadman_ok"] is True and out["deadman_tripped"] is False
    assert out["last_heartbeat_age_s"] == 1.0 and out["halt"] is False and out["flatten"] is False and out["openings_blocked"] is False
    assert out["owner_detail"]["equity"] == "1234.5" and out["owner_detail"]["open_positions"] == 1
    assert out["source"] == "heartbeat.json" and str(d) not in json.dumps(out, default=str)
    os.utime(hb, (NOW - 6.0, NOW - 6.0))
    stale = F.mt5_bridge(tmp_path, env={F.MT5_DIR_ENV: str(d)}, now=NOW)
    assert stale["status"] == "UNKNOWN" and stale["reason"] == "HEARTBEAT_STALE" and stale["deadman_tripped"] is True
    assert stale["last_heartbeat_age_s"] == 6.0 and stale["connected"] is None
    os.utime(hb, (NOW + 60, NOW + 60))
    assert F.mt5_bridge(tmp_path, env={F.MT5_DIR_ENV: str(d)}, now=NOW)["reason"] == "HEARTBEAT_FUTURE_TIMESTAMP"
    for bad in ("{not json", '{"equity": NaN}', "[1, 2]"):
        _write(d / "heartbeat.json", bad, mtime=NOW)
        out = F.mt5_bridge(tmp_path, env={F.MT5_DIR_ENV: str(d)}, now=NOW)
        assert out["status"] == "UNKNOWN" and out["reason"] == "HEARTBEAT_CORRUPT" and out["deadman_tripped"] is True


def test_mt5_halt_flatten_or_a_disconnected_ea_block_openings(tmp_path):
    d = tmp_path / "state" / "mt5_bridge"
    _write(d / "heartbeat.json", _heartbeat(), mtime=NOW)
    (d / "GLOBAL_HALT.txt").write_text("x")
    out = F.mt5_bridge(tmp_path, env={}, now=NOW)
    assert out["status"] == "OK" and out["halt"] is True and out["openings_blocked"] is True
    (d / "GLOBAL_HALT.txt").unlink()
    (d / "FLATTEN").write_text("{}")
    assert F.mt5_bridge(tmp_path, env={}, now=NOW)["flatten"] is True
    (d / "FLATTEN").unlink()
    _write(d / "heartbeat.json", _heartbeat(connected=False), mtime=NOW)
    out = F.mt5_bridge(tmp_path, env={}, now=NOW)
    assert out["connected"] is False and out["openings_blocked"] is True


def test_reader_refuses_symlinks_and_oversized_files(tmp_path):
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (F.MAX_FILE_BYTES + 1))
    assert F.read_json(big)[0] == "TOO_LARGE"
    link = tmp_path / "link.json"
    try:
        link.symlink_to(_write(tmp_path / "real.json", {"a": 1}))
    except OSError:
        pytest.skip("symlinks need privilege here")
    assert F.read_json(link)[0] == "NOT_REGULAR"


def test_reader_reparses_only_when_the_file_changes(tmp_path):
    p = _write(tmp_path / "a.json", {"v": 1}, mtime=NOW)
    assert F.read_json(p)[:2] == ("OK", {"v": 1})
    _write(p, {"v": 22}, mtime=NOW + 1)
    assert F.read_json(p)[:2] == ("OK", {"v": 22})
    assert F.read_json(p, floats=False)[1] == {"v": 22}
    _write(p, {"v": 1.5}, mtime=NOW + 2)
    assert F.read_json(p)[1] == {"v": Decimal("1.5")} and F.read_json(p, floats=False)[0] == "CORRUPT"


# ------------------------------------------------------------------------------------------------ fleet reconciler receipt
def _receipt(now_ms: int, **over):
    from apex.live import fleet_reconciler as FR
    body = {"schema": FR.RECEIPT_SCHEMA, "module": FR.MODULE_ID, "phase": "boot", "ts_utc": "2027-01-15T08:00:00.000Z", "now_ms": now_ms,
            "findings": [{"kind": "ORPHAN_CANCELLED", "rail": "HL_UNIVERSAL_PERP_HIP3", "detail": {"cloid": "0xabc"}},
                         {"kind": "FOREIGN_ORDER", "rail": f"wallet {ADDR}", "detail": {"addr": ADDR}}],
            "halts": [], "global_halt": None, "rails_halted": ["HL_UNIVERSAL_PERP_HIP3"], "rails_cleared": [], "verdict": "RAIL_HALT",
            "breaker_trips": [{"rail": "HL_UNIVERSAL_PERP_HIP3"}], "prev_receipt_sha256": None}
    body.update(over)
    return FR.seal_receipt(body)


def test_fleet_receipt_sealed_by_the_reconciler_reads_ok_with_the_panel_shape(tmp_path):
    d = tmp_path / "state" / "mainnet_fleet"
    _write(d / F.FLEET_RECEIPT, _receipt(int((NOW - 30) * 1000)))
    out = F.fleet_reconcile(tmp_path, env={}, now=NOW)
    assert out["status"] == "OK" and out["pass_kind"] == "boot" and out["at_utc"].startswith("2027-01-15")
    assert [f["code"] for f in out["findings"]] == ["ORPHAN_CANCELLED", "FOREIGN_ORDER"]
    assert all(set(f) == {"code", "rail"} for f in out["findings"])
    assert out["breaker"] == {"tripped": True, "trips": 1} and out["age_s"] == 30.0 and out["verdict"] == "RAIL_HALT"
    assert "finding_details" in out["owner_detail"]


def test_fleet_receipt_tampered_stale_float_or_missing_is_unknown_without_findings(tmp_path):
    d = tmp_path / "state" / "mainnet_fleet"
    assert F.fleet_reconcile(tmp_path, env={}, now=NOW)["reason"] == "MISSING"
    doc = _receipt(int(NOW * 1000))
    doc["verdict"] = "PASS"                                                  # tampered after sealing
    _write(d / F.FLEET_RECEIPT, doc)
    out = F.fleet_reconcile(tmp_path, env={}, now=NOW)
    assert out["status"] == "UNKNOWN" and out["reason"] == "RECEIPT_SEAL_MISMATCH" and "findings" not in out
    _write(d / F.FLEET_RECEIPT, _receipt(int((NOW - F.FLEET_STALE_S - 5) * 1000)))
    out = F.fleet_reconcile(tmp_path, env={}, now=NOW)
    assert out["status"] == "UNKNOWN" and out["reason"] == "RECEIPT_STALE" and "findings" not in out and out["age_s"] > F.FLEET_STALE_S
    raw = json.dumps(_receipt(int(NOW * 1000))).replace('"now_ms": ', '"x": 1.5, "now_ms": ')
    _write(d / F.FLEET_RECEIPT, raw)
    assert F.fleet_reconcile(tmp_path, env={}, now=NOW)["reason"] == "CORRUPT"


def test_fleet_seal_check_matches_the_reconcilers_own(tmp_path):
    from apex.live import fleet_reconciler as FR
    good = _receipt(int(NOW * 1000))
    cases = [good, {**good, "verdict": "PASS"}, {**good, "schema": "x"}, {k: v for k, v in good.items() if k != "receipt_sha256"},
             {**good, "receipt_sha256": "zz"}, [1]]
    for doc in cases:
        assert F.receipt_seal_ok(doc)[0] == FR.verify_reconcile_receipt(doc)["ok"]


# ------------------------------------------------------------------------------------------------ carry runner
def test_carry_status_written_by_the_runner_reads_ok(tmp_path):
    from apex.carry_exec import live_runner as LR
    status = tmp_path / F.CARRY_STATUS
    LR.offline_status(LR.PAPER_SHADOW, tmp_path / "carry_state", status, {}, int((NOW - 10) * 1000))
    out = F.carry_runner(tmp_path, now=NOW)
    assert out["status"] == "OK" and out["mode"] == "PAPER_SHADOW" and out["armed"] is False and out["netting_disabled"] is True
    assert out["offline"] is True and out["halt"] is False and out["age_s"] == 10.0 and out["hype_leg_held"] is False
    assert "posture" in out["owner_detail"]


def test_carry_live_doc_reports_the_hype_leg_halt_and_arming(tmp_path):
    doc = {"schema": F.CARRY_SCHEMA, "mode": "LIVE_MAINNET_CANARY", "posture": {"sends": True, "reduce_only": False},
           "effective": {"halt": False, "flatten": True, "global_halt": False, "reduce_only": False},
           "heartbeat": {"wall_ms": int(NOW * 1000), "passes": 7}, "coins": {"HYPE": {"legs": {"spot": "12.5", "perp": "-12.5"}}}}
    _write(tmp_path / F.CARRY_STATUS, doc)
    out = F.carry_runner(tmp_path, now=NOW)
    assert out["armed"] is True and out["halt"] is True and out["flatten"] is True and out["hype_leg_held"] is True and out["passes"] == 7


def test_carry_stale_corrupt_or_foreign_status_is_unknown_and_has_no_mode_key(tmp_path):
    p = tmp_path / F.CARRY_STATUS
    cases = [None, "{oops", {"schema": "other", "mode": "LIVE_MAINNET_FULL"},
             {"schema": F.CARRY_SCHEMA, "mode": "LIVE_MAINNET_FULL", "heartbeat": {"wall_ms": int((NOW - 500) * 1000)}},
             {"schema": F.CARRY_SCHEMA, "mode": "LIVE_MAINNET_FULL", "heartbeat": {}}]
    for doc in cases:
        if doc is not None:
            _write(p, doc)
        out = F.carry_runner(tmp_path, now=NOW)
        assert out["status"] == "UNKNOWN", doc
        assert not {"mode", "netting_disabled", "hype_leg_held", "armed"} & set(out), out   # the panel draws any present mode as live
    assert F.carry_runner(tmp_path, now=NOW)["reason"] == "NO_TIMESTAMP"


# ------------------------------------------------------------------------------------------------ kernels
def test_kernels_report_the_six_stage_kernels_and_cache():
    out = F.kernels(ROOT, now=NOW)
    assert out["status"] == "OK", out
    from apex import core_bridge as CB
    assert set(out["kernels"]) == set(CB.STAGE_KERNELS) | {F.NAPI_STAGE_KERNEL} and len(out["kernels"]) == 6
    assert set(out["kernels"].values()) <= {"native", "twin"}
    assert out["contracts"]["stage_kernels"] == f"stage_kernels/{CB.STAGE_KERNELS_CONTRACT_VERSION}"
    assert set(out["groups"]) == {"speed_stack", "solana_amm", "multichain_amm", "fleet_kernels"}
    assert out["napi"]["js_contract_version"] == CB.STAGE_KERNELS_CONTRACT_VERSION
    assert isinstance(out["rebuild_needed"], bool)
    assert out["rebuild_needed"] is (bool(out["twin_kernels"]) or out["wheel_older_than_source"] or not out["rust_built"])
    calls = []
    again = F.kernels(ROOT, now=NOW + 1, build=lambda r: calls.append(r) or {"kernels": {}})
    assert calls == [] and again["kernels"] == out["kernels"] and again["age_s"] == 1.0


def test_kernels_failing_report_is_unknown_and_napi_without_binary_is_twin(tmp_path):
    def boom(_root):
        raise ImportError("no bridge")
    out = F.kernels(tmp_path, now=NOW, build=boom)
    assert out["status"] == "UNKNOWN" and out["reason"] == "KERNEL_REPORT_FAILED:ImportError" and "kernels" not in out
    napi = F.napi_status(tmp_path, 2)
    assert napi["state"] == "twin" and napi["binary_present"] is False
    nd = tmp_path / "rust" / "apex-napi"
    _write(nd / "fleet_twins.mjs", "export const STAGE_KERNELS_CONTRACT_VERSION = 2;\n", mtime=NOW - 100)
    _write(nd / "src" / "lib.rs", "//", mtime=NOW - 100)
    (nd / "apex_napi.node").write_bytes(b"\0")
    os.utime(nd / "apex_napi.node", (NOW, NOW))
    assert F.napi_status(tmp_path, 2)["state"] == "native"
    assert F.napi_status(tmp_path, 3)["state"] == "twin"                    # the Python stage contract moved on: rebuild
    os.utime(nd / "src" / "lib.rs", (NOW + 5, NOW + 5))
    assert F.napi_status(tmp_path, 2)["state"] == "twin"


# ------------------------------------------------------------------------------------------------ the server routes
def test_every_live_route_is_served_and_classified_for_the_security_audit():
    assert set(LIVE_ROUTES) <= set(S.routes()) and set(LIVE_ROUTES) <= SA.VIEWER_SAFE_API_ROUTES
    assert not set(LIVE_ROUTES) & set(S.LICENSED_ALLOWED_GET_PATHS)


def test_owner_gets_owner_detail_viewer_does_not_and_addresses_are_masked(server, phones, root):
    _R, _v, vtok = phones
    _write(root / "state" / "mainnet_fleet" / F.FLEET_RECEIPT, _receipt(int(time.time() * 1000)))
    _write(root / "state" / "mt5_bridge" / "heartbeat.json", _heartbeat())
    for path in ("/api/live/fleet_reconcile", "/api/live/mt5_bridge"):
        code, body, hdr = _req(server, path, headers={"X-APEX-Token": TOKEN})
        owner = json.loads(body)
        assert code == 200 and hdr["Cache-Control"] == "no-store" and owner["status"] == "OK" and "owner_detail" in owner
        code, body, hdr = _req(server, path, headers={"X-APEX-Token": vtok})
        viewer = json.loads(body)
        assert code == 200 and hdr["Cache-Control"] == "no-store" and viewer["status"] == "OK"
        assert "owner_detail" not in set(_keys(viewer)) and ADDR not in body.decode()
    assert viewer is not None
    fleet = json.loads(_req(server, "/api/live/fleet_reconcile", headers={"X-APEX-Token": vtok})[1])
    assert fleet["findings"][1]["rail"].startswith("wallet 0xab12") and ADDR not in fleet["findings"][1]["rail"]


def test_missing_sources_answer_unknown_through_the_server_and_never_leak_the_root(server, phones, root):
    _R, _v, vtok = phones
    for tok in (TOKEN, vtok):
        for path in LIVE_ROUTES[:3]:
            code, body, hdr = _req(server, path, headers={"X-APEX-Token": tok})
            out = json.loads(body)
            assert code == 200 and out["status"] == "UNKNOWN" and out["schema"] == F.SCHEMA and hdr["Cache-Control"] == "no-store"
            assert str(root) not in body.decode() and str(root).replace("\\", "/") not in body.decode()


def test_licensed_and_tokenless_requests_are_refused(server, phones):
    _R, _v, vtok = phones
    for path in LIVE_ROUTES:
        assert _req(server, path)[0] == 401
        assert _req(server, path + "?edition=terminal", headers={"X-APEX-Token": TOKEN})[0] == 403
        assert _req(server, path, headers={"X-APEX-Token": vtok, "X-APEX-Edition": "terminal"})[0] == 403


def test_kernels_route_answers_the_panel_shape(server):
    code, body, hdr = _req(server, "/api/live/kernels", headers={"X-APEX-Token": TOKEN})
    out = json.loads(body)
    assert code == 200 and hdr["Cache-Control"] == "no-store"
    assert out["status"] == "OK" and isinstance(out["kernels"], dict) and isinstance(out["rebuild_needed"], bool)
    assert out["kernels"][F.NAPI_STAGE_KERNEL] == "twin"                    # the test root has no compiled addon


# ------------------------------------------------------------------------------------------------ import hygiene
def test_the_reader_module_loads_no_trading_code_at_import():
    code = ("import sys, apex; base = set(sys.modules); import apex.live.live_status_feeds; "
            "bad = sorted(m for m in set(sys.modules) - base if m.startswith('apex') and m not in ('apex.live', 'apex.live.live_status_feeds')); "
            "print(bad); assert not bad")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
