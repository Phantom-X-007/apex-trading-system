"""Wave 57 Batch A3 (Pure Lane A) regression suite:
Strategy Truth, Causality, Go-Live Preflight, Cockpit Performance, Rust N-API Probe & Operator Docs.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import time
import urllib.error
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex import dr_drill_verifier as DRV
from apex import estate_verticals_gap_auditor as EVGA
from apex import funding_monitor as FM
from apex import intel_aggregator as IA
from apex import multi_venue_golive_connector as MVGC
from apex import rust_build as RB
from apex import tuesday_golive_preflight as TGP
from apex import universal_strategy_infra_adapter as USIA
from apex import zero_collateral_golive_readiness as ZCG


@pytest.fixture(scope="module", autouse=True)
def _dr_behaviour_drills_once():
    """R-043: every DR snapshot carries the five behaviour drills, which run the real mainnet loop and carry runner (~5 s). They run
    once, for real, per module here; each snapshot this module builds reuses that report."""
    report = DRV.behaviour.run_behaviour_drills()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(DRV.behaviour, "run_behaviour_drills", lambda root=None: copy.deepcopy(report))
        yield
from apex.app import apex2_data as A2
from apex.app import cockpit_data as CD
from apex.app import data as D
from apex.data import funding as FUNDING
from apex.fund import benchmark_certifier as BC
from apex.fund import forward_books_universal_scorer as FBOOK
from apex.fund import hl_shadow as HS
from apex.fund import lake_full_utilization_suite as LAKE
from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import live_rail_promotion_matrix as RAILS
from apex.fund import max_profit_live_blueprint as MPB
from apex.fund import pilot_twin as PT
from apex.strategies import portfolio_blender as PB
from apex.trials import REGISTRY_TRIALS
import scripts.refresh_live_master_app as REFRESH

REPO_ROOT = Path(__file__).resolve().parents[1]
BASE_NOW_MS = 1_796_250_000_000  # 2026-12-02T22:26:40Z (distinct from DR SAMPLE_NOW_MS)
RECENT_ISO = "2026-12-02T22:20:00Z"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, obj: object) -> Path:
    return _write(path, json.dumps(obj, indent=2) + "\n")


# ===========================================================================
# 1. Cold /api/cockpit latency & viewer isolation
# ===========================================================================
def test_cold_cockpit_latency_under_1_5s_and_viewer_isolated():
    # Clear module caches to simulate cold first request
    with A2._SUITE_LOCK:
        A2._TOTAL_SYSTEM_CACHE.update({"fn_id": None, "payload": None})
        A2._TOTAL_SYSTEM_WARM_EVENT = None
        A2._TOTAL_SYSTEM_WARM_FN_ID = None
    with A2._FLASHLOAN_COMPUTE_LOCK:
        A2._FLASHLOAN_MEV_CACHE.update({"fn_key": None, "payload": None})
        A2._FLASHLOAN_RETRY_AT = 0.0

    t0 = time.perf_counter()
    owner_doc = A2.cockpit(REPO_ROOT, role="owner", total_system_wait_s=1.5)
    cold_s = time.perf_counter() - t0
    assert cold_s < 1.5, f"Cold cockpit took {cold_s:.3f}s (must be < 1.5s)"
    assert isinstance(owner_doc, dict)

    t1 = time.perf_counter()
    viewer_doc = A2.cockpit(REPO_ROOT, role="viewer", total_system_wait_s=1.5)
    viewer_s = time.perf_counter() - t1
    assert viewer_s < 1.5, f"Viewer cockpit took {viewer_s:.3f}s (must be < 1.5s)"
    assert viewer_doc.get("role") == "viewer" or viewer_doc.get("viewer_mode") is True or "live_launch_hub" not in viewer_doc
    # Let any background warmer thread settle before subsequent tests run in this process
    ev = A2._TOTAL_SYSTEM_WARM_EVENT
    if ev is not None:
        ev.wait(timeout=15.0)
    fl_t = A2._FLASHLOAN_WARM_THREAD
    if fl_t is not None and fl_t.is_alive():
        fl_t.join(timeout=10.0)


# ===========================================================================
# 2. Unwired 7-Rail Honesty, Proven-Ready Cleanup & Hardened Matrix Verifier
# ===========================================================================
def test_unwired_7_rail_honesty_and_policy_truth():
    pol = CD.build_mainnet_execution_policy()
    assert pol["all_7_rails_mainnet_ready"] is False
    assert pol["all_16_pillars_mainnet_ready"] is False
    assert pol["all_12_master_engines_mainnet_ready"] is False
    assert "NOT WIRED TO A LIVE ENTRY POINT" in pol["seven_rail_fleet_status"]
    assert pol["hl_mainnet_per_coin_cap_rule"] == "cap_usd * MAX_COIN"
    assert pol["micro_canary_scope"] == "UNWIRED_7_RAIL_FLEET_RUNTIME_ONLY"
    assert pol["testnet_retired"] is False  # derived from snapshot, not hardcoded True!

    pol_with_snap = CD.build_mainnet_execution_policy({"testnet_retired": True})
    assert pol_with_snap["testnet_retired"] is True


def test_universal_strategy_proven_ready_cleaned_and_ws_book_cache_helper():
    for bad_id in (
        "alpha.frama_regime",
        "alpha.asia_breakout",
        "carry_exec.ws_book_cache",
        "strategies.hip3_weekend_gap_arb",
    ):
        assert bad_id not in USIA.PROVEN_READY_STRATEGY_IDS

    helper_entry = USIA.CURATED_CATALOG.get("carry_exec/ws_book_cache")
    assert helper_entry is not None
    assert helper_entry.status == USIA.STATUS_HELPER
    assert helper_entry.helper_role == "SUPPORT_HELPER"

    snap = USIA.build_universal_strategy_registry_snapshot(REPO_ROOT, as_of_ms=BASE_NOW_MS, include_proof=False)
    assert USIA.verify_registry_snapshot(snap) is True
    # Wave 62: pinned to the catalog's own count; catalog_derived_counts fails naming any module without a row.
    pins = USIA.catalog_derived_counts(REPO_ROOT)
    assert snap["summary"]["active_strategy_count"] == pins["active_strategy_count"]
    assert snap["summary"]["total_modules"] == pins["total_modules"]


def test_live_rail_matrix_verifier_and_data_py_reject_semantic_tamper(tmp_path: Path):
    for rid, gate_txt in RAILS.RAIL_OWNER_ARMING_GATES.items():
        assert "BUILT" in gate_txt and "NOT WIRED TO A LIVE ENTRY POINT" in gate_txt, rid
        assert "APEX_MAINNET_MODE" in gate_txt and "APEX_UNIVERSAL_FLEET_MASTER_ARMED=1" in gate_txt, rid

    st = tmp_path / "state"
    snap = RAILS.write_live_rail_promotion_matrix_snapshot(
        st / "live_rail_promotion_matrix.json",
        repo_root=REPO_ROOT,
        as_of_ms=BASE_NOW_MS,
    )
    assert RAILS.verify_live_rail_matrix_snapshot(snap) is True
    loaded = D.live_rail_promotion_matrix_snapshot(st)
    assert loaded["available"] is True and loaded["status"] == "verified"
    assert loaded["active_strategies_count"] == USIA.catalog_derived_counts(REPO_ROOT)["active_strategy_count"]

    # Semantically tamper sticky_bleeder_blocked AND re-seal with a valid dual SHA-256:
    # hardened verifier & apex/app/data.py MUST still fail closed!
    tampered = copy.deepcopy(snap)
    for fam in tampered["families"]:
        if fam["family_id"] == "LIQUIDATION_REBOUND":
            fam["sticky_bleeder_blocked"] = False
            fam["quant_proof_gate"] = RAILS.QUANT_PROOF_PROVEN_READY
    unsigned = {k: v for k, v in tampered.items() if k not in ("snapshot_sha256", "content_sha256")}
    digest = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    ).hexdigest()
    tampered["snapshot_sha256"] = digest
    tampered["content_sha256"] = digest

    assert RAILS.verify_live_rail_matrix_snapshot(tampered) is False
    bad_st = tmp_path / "bad_state"
    _write_json(bad_st / "live_rail_promotion_matrix.json", tampered)
    bad_loaded = D.live_rail_promotion_matrix_snapshot(bad_st)
    assert bad_loaded["available"] is False and bad_loaded["status"] == "tampered"


# ===========================================================================
# 3. Go-Live Preflight, data.py Banner/Defaults & Multi-Venue Connector
# ===========================================================================
def _make_live_preflight_fixture(root: Path, *, now_ms: int = BASE_NOW_MS) -> Path:
    sol_rel = "contracts/ApexAtomicFlashExecutor.sol"
    sol_src = "// SPDX-License-Identifier: MIT\npragma solidity 0.8.39;\ncontract ApexAtomicFlashExecutor {}\n"
    _write(root / sol_rel, sol_src)
    bc = "0x6080604052"
    bc_sha = hashlib.sha256(bc.encode("utf-8")).hexdigest()
    _write_json(root / "mev_bot" / "launch_lock.json", {
        "schema": TGP.LAUNCH_LOCK_SCHEMA,
        "owner": "Phantom-X-007",
        "sealedAtUtc": "2026-11-26T03:21:55.915Z",
        "lockedFileCount": 1,
        "expectedBytecodeSha256": bc_sha,
        "files": {sol_rel: hashlib.sha256(sol_src.encode("utf-8")).hexdigest()},
    })
    _write_json(root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json", {
        "contractName": "ApexAtomicFlashExecutor",
        "compilerVersion": "0.8.39",
        "bytecodeSha256": bc_sha,
        "deployedBytecodeBytes": 4096,
        "bytecode": bc,
    })
    oms_lines = [f"{n} = {'True' if n in TGP.LAUNCH_POSTURE_ON else 'False'}" for n in TGP.ALL_OMS_SWITCHES]
    _write(root / "apex" / "live" / "oms_switches.py", "\n".join(oms_lines) + "\n")
    mn = root / "state" / "mainnet"
    _write_json(mn / "config.json", {
        "cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03, "runner": "stack_combo", "exch_stops": True,
        "address": "0x1111111111111111111111111111111111111111",
        "agent_address": "0x2222222222222222222222222222222222222222",
    })
    _write_json(mn / "readiness.json", {
        "ran": RECENT_ISO, "ready": True, "cap_usd": 5000,
        "items": [{"key": "account", "ok": True, "who": "system", "detail": "ok"}],
    })
    _write_json(mn / "dry_run.json", {
        "ran": RECENT_ISO, "ok": True, "preview": False, "cap_usd": 5000,
        "orders": 10, "failed": 0, "held_back": [],
    })
    _write_json(root / "state" / "fund" / "health.json", {
        "clock": {"skew_s": "0.1", "prev_skew_s": "0.1", "at": RECENT_ISO},
    })
    # Live non-sample DR drill snapshot (<24h)
    _write_json(root / "state" / "dr_drill.json", _live_dr_snapshot(now_ms))
    return root


def _live_dr_fixtures(now_ms: int) -> dict:
    """DR1-DR9 fixtures observed on the live host: still all-PASS, but NOT the built-in offline sample.

    PR #487 rejects any snapshot whose drills hash to ``DRV.sample_fixtures`` output (whatever ``now_ms`` is), so the
    positive fixture must carry genuinely different observations: the real server host id, its peer and gas wallet.
    """
    fx = copy.deepcopy(DRV.sample_fixtures(now_ms))
    fx[DRV.DR1]["gas_wallet_hype_usd"] = "80"
    fx[DRV.DR5]["apex_host_id"] = "tokyo-vps-01"
    fx[DRV.DR5]["peer_host_id"] = "pc-home-3"
    return fx


def _live_dr_snapshot(now_ms: int) -> dict:
    snap = DRV.build_dr_drill_snapshot(_live_dr_fixtures(now_ms), now_ms=now_ms)
    assert snap["all_drills_passed"] is True and DRV.verify_dr_drill_snapshot(snap)
    assert hashlib.sha256(TGP._canonical_json(snap["drills"])).hexdigest() != TGP._DR_BUILTIN_SAMPLE_DRILLS_SHA256
    return snap


def test_tuesday_golive_preflight_zero_testnet_strict_armed_bytecode_server_key_oms_drift_and_dr_drill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = _make_live_preflight_fixture(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-vps-01")

    # 1. Default build_tuesday_golive_snapshot pins SEALED_EXECUTOR_BYTECODE_SHA256 -> placeholder bytecode BLOCKED
    pinned = TGP.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS)
    assert any(g["gate_id"] == "mev_launch_lock_integrity" for g in pinned["system_blockers"])

    # 2. Zero-Testnet: missing testnet soak is NEVER a blocker
    snap = TGP.build_tuesday_golive_snapshot(root, now_ms=BASE_NOW_MS, expected_sealed_bytecode_sha256=None)
    assert not any(g["gate_id"] == "mainnet_testnet_soak" for g in snap["system_blockers"])
    assert snap["track2_funded_mainnet"]["testnet_soak"]["retired"] is True
    assert snap["track2_funded_mainnet"]["testnet_soak"]["blocking"] is False

    # 3. server_key.json receipt accepted for mainnet_launcher_ps1 (wrong host refused!)
    _write_json(root / "state" / "mainnet" / "server_key.json", {
        "ok": True, "agent_address": "0x2222222222222222222222222222222222222222", "host": "wrong-host",
    })
    t2_wrong = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    g_wrong = {g["gate_id"]: g for g in t2_wrong["gates"]}["mainnet_launcher_ps1"]
    assert g_wrong["category"] == TGP.CATEGORY_OWNER_ACTION and g_wrong["ok"] is False

    _write_json(root / "state" / "mainnet" / "server_key.json", {
        "ok": True, "agent_address": "0x2222222222222222222222222222222222222222", "host": "tokyo-vps-01",
    })
    t2_ok = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    g_ok = {g["gate_id"]: g for g in t2_ok["gates"]}["mainnet_launcher_ps1"]
    assert g_ok["category"] == TGP.CATEGORY_SYSTEM_OK and g_ok["ok"] is True

    # 4. Strict ARMED receipt validation rejects literal "garbage" & missing MAC
    _write(root / "state" / "mainnet" / "ARMED", "garbage\n")
    t2_garb = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert {g["gate_id"]: g for g in t2_garb["gates"]}["mainnet_armed"]["category"] == TGP.CATEGORY_SYSTEM_BLOCKER
    assert t2_garb["flags"]["armed_valid"] is False

    _write_json(root / "state" / "mainnet" / "ARMED", {"at": RECENT_ISO, "host": "tokyo-vps-01"})
    t2_nomac = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert {g["gate_id"]: g for g in t2_nomac["gates"]}["mainnet_armed"]["category"] == TGP.CATEGORY_SYSTEM_BLOCKER

    _write_json(root / "state" / "mainnet" / "ARMED", {
        "at": RECENT_ISO, "host": "tokyo-vps-01", "cap_usd": 5000, "mac": "a" * 64,
    })
    t2_armed = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    assert {g["gate_id"]: g for g in t2_armed["gates"]}["mainnet_armed"]["category"] == TGP.CATEGORY_SYSTEM_OK
    assert t2_armed["flags"]["armed_valid"] is True

    # 5. OMS launch_posture drift (STAGGER_FULL_PASS=True or FOREIGN_HALT_REDUCE=False) emits OWNER_ACTION_REQUIRED
    drift_lines = [
        f"{n} = {'True' if (n in TGP.LAUNCH_POSTURE_ON and n != 'FOREIGN_HALT_REDUCE') or n == 'STAGGER_FULL_PASS' else 'False'}"
        for n in TGP.ALL_OMS_SWITCHES
    ]
    _write(root / "apex" / "live" / "oms_switches.py", "\n".join(drift_lines) + "\n")
    t2_drift = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    g_oms = {g["gate_id"]: g for g in t2_drift["gates"]}["mainnet_oms_switches"]
    assert g_oms["category"] == TGP.CATEGORY_OWNER_ACTION
    assert "STAGGER_FULL_PASS" in g_oms["detail"] and "FOREIGN_HALT_REDUCE" in g_oms["detail"]

    # 6. DR drill gate passes live non-sample, rejects offline SAMPLE_NOW_MS and missing file
    g_dr_ok = {g["gate_id"]: g for g in t2_ok["gates"]}["dr_drill"]
    assert g_dr_ok["category"] == TGP.CATEGORY_SYSTEM_OK and g_dr_ok["ok"] is True
    # PR #487: the built-in sample drills re-stamped with a live, fresh now_ms are still sample provenance
    restamped_sample_dr = DRV.build_dr_drill_snapshot(DRV.sample_fixtures(BASE_NOW_MS), now_ms=BASE_NOW_MS)
    assert DRV.verify_dr_drill_snapshot(restamped_sample_dr)
    _write_json(root / "state" / "dr_drill.json", restamped_sample_dr)
    t2_restamped = TGP.evaluate_live_account_track(root, now_ms=BASE_NOW_MS)
    g_restamped = {g["gate_id"]: g for g in t2_restamped["gates"]}["dr_drill"]
    assert g_restamped["category"] == TGP.CATEGORY_OWNER_ACTION and g_restamped["ok"] is False
    assert "sample" in g_restamped["detail"]
    sample_dr =DRV.build_dr_drill_snapshot(DRV.sample_fixtures(DRV.SAMPLE_NOW_MS), now_ms=DRV.SAMPLE_NOW_MS)
    _write_json(root / "state" / "dr_drill.json", sample_dr)
    t2_sample_dr = TGP.evaluate_live_account_track(root, now_ms=DRV.SAMPLE_NOW_MS + 60_000)
    assert {g["gate_id"]: g for g in t2_sample_dr["gates"]}["dr_drill"]["category"] == TGP.CATEGORY_OWNER_ACTION


def test_data_py_golive_banner_and_kill_switch_unknown_defaults(tmp_path: Path):
    snap = TGP.build_offline_sample_snapshot()
    st = tmp_path / "state"
    golive_fp = st / "tuesday_golive.json"
    _write_json(golive_fp, snap)
    banner = D.tuesday_golive_snapshot(golive_fp)
    assert banner["available"] is True
    assert banner["verdict"] == snap["overall_verdict"]
    assert banner["checks_total"] == snap["summary"]["total_gates"]
    assert banner["owner_action_count"] == snap["summary"]["owner_action_count"]
    assert banner["system_blocker_count"] == 0
    assert banner["mainnet_armed"] is False

    # Non-READY kill switches (e.g. TRIPPED + BORROW_LOCKED) must NOT be counted as ready!
    board = IA._build_master_desks_board(
        {k: {"status": "MISSING", "data_origin": "MISSING", "age_ms": None, "summary": {}} for k in IA._FEEDS},
        {},
        {
            "meme_shield_desk": {"killed": True, "consecutive_losses": 5, "net_sol": "0", "rug_launches_blocked": 1},
            "usd_rate_map": {
                "box_stress_regime": "ELEVATED", "allow_new_borrowing": False, "clears_rate_arb_bar": False,
                "cheapest_borrow_venue": "aave", "cheapest_borrow_instrument": "USDC", "cheapest_borrow_apr_pct": "5.00",
                "highest_yield_venue": "hl", "highest_yield_instrument": "BTC", "highest_yield_apr_pct": "8.00",
                "net_rate_edge_pct": "3.00", "box_stress_bp": "60", "deribit_box_stress_bp": "55",
                "lend_into_spike": False, "sleeve_leverage_multiplier": "0.50",
                "valid_box_count": 2, "valid_rate_count": 4, "rows": [],
            },
        },
    )
    assert board["summary_counts"]["kill_switch_ready_desks"] == 8
    assert board["summary_counts"]["kill_switch_ready_desks"] == sum(
        1 for d in board["desks"] if d.get("kill_switch") == "READY"
    )
    # In data.py sanitizer, omitted kill_switch defaults to UNKNOWN and omitted ready count defaults to 0
    sanitized = D._sanitize_master_desks_board({"desks": [{"desk_id": "trend", "name": "Trend"}]})
    assert sanitized is not None
    assert sanitized["desks"][0]["kill_switch"] == "UNKNOWN"
    assert sanitized["summary_counts"]["kill_switch_ready_desks"] == 0


def test_multi_venue_connector_icmarkets_mt5_authorized_disarmed():
    snap = MVGC.build_multi_venue_golive_snapshot(probe_public_apis=False)
    assert MVGC.verify_snapshot(snap) is True
    guards = {g["venue_id"]: g for g in snap["guards"]}
    assert guards["icmarkets_mt5"]["status"] == MVGC.LIVE_AUTHORIZED_DISARMED
    assert guards["icmarkets_mt5"]["guard_verified"] is True
    assert snap["summary"]["demo_only_venues_count"] == 0
    assert snap["summary"]["live_authorized_disarmed_venues_count"] == 1
    assert MVGC.validate_venue_allocation({"icmarkets_mt5": "0.10"})["allocations"]["icmarkets_mt5"] == "0.1"
    with pytest.raises(MVGC.HardLineRefusal) as exc_info:
        MVGC.validate_venue_allocation({"drift": "0.01"})
    assert exc_info.value.code == MVGC.DRIFT_PERMANENTLY_HARD_BLOCKED


# ===========================================================================
# 4. Strategy Research Integrity, Causality & Data Correctness
# ===========================================================================
def test_p10_defi_yield_no_lookahead_and_evga_projection_honest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Create local pre-holdout llama stable + 3 protocol TVL parquets
    data_dir = tmp_path / "data"
    llama_dir = data_dir / "llama"
    tvl_dir = llama_dir / "tvl"
    tvl_dir.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
    pd.DataFrame({"supply": np.linspace(1.5e11, 1.7e11, len(idx))}, index=idx).to_parquet(llama_dir / "stable.parquet")
    for i, tok in enumerate(("AAVE", "PENDLE", "MKR")):
        vals = (5e8 + i * 1e8) * (1.0 + 0.1 * np.sin(np.linspace(0, 6 + i, len(idx))))
        pd.DataFrame({"tvl": vals}, index=idx).to_parquet(tvl_dir / f"{tok}.parquet")

    def _fake_rec(net_bps_list):
        return {
            "is_live_data": False, "data_origin": "OFFLINE_FIXTURE_SYNTHETIC", "source_status": "OFFLINE",
            "pool_count": len(net_bps_list), "top_net_yield_bps": str(max(net_bps_list)),
            "ranked_net_yields": [
                {"protocol": f"P{i}", "net_yield_bps": f"{b:.2f}"} for i, b in enumerate(net_bps_list)
            ],
            "snapshot_sha256": "a" * 64,
        }

    monkeypatch.setattr(LAKE, "record_p10_defi_net_yields", lambda **kw: _fake_rec([200.0, 300.0, 400.0]))
    b1 = LAKE.build_p10_defi_yield_router_book(data_dir, allow_network=False, transport=None, now_ms=BASE_NOW_MS)
    monkeypatch.setattr(LAKE, "record_p10_defi_net_yields", lambda **kw: _fake_rec([1800.0, 1500.0, 900.0]))
    b2 = LAKE.build_p10_defi_yield_router_book(data_dir, allow_network=False, transport=None, now_ms=BASE_NOW_MS)

    # Historical backtest stats & causal proof MUST be bit-for-bit identical regardless of today's live quotes!
    assert b1["router_allocation"]["stats"] == b2["router_allocation"]["stats"]
    assert b1["causal_proof"]["prefix_sha256"] == b2["causal_proof"]["prefix_sha256"]
    assert b1["router_allocation"]["current_quote_allocation"]["used_in_historical_backtest"] is False
    assert b1["router_allocation"]["current_quote_allocation"]["weighted_net_yield_bps"] != (
        b2["router_allocation"]["current_quote_allocation"]["weighted_net_yield_bps"]
    )

    # Empty data root -> 0/13 covered and 0.00% projected EVGA utilization (no tautological 100%)
    empty_res = LAKE.run_lake_full_utilization_suite(
        REPO_ROOT, data_root=tmp_path / "empty", state_root=tmp_path / "st",
        allow_network=False, now_ms=BASE_NOW_MS, write_files=False,
    )
    assert LAKE.verify_lake_suite_snapshot(empty_res) is True
    assert empty_res["domains_covered_count"] == 0
    assert empty_res["projected_evga_utilization_pct"] == "0.00"


def test_forward_books_as_of_cutoff_nested_binance_zero_funding_and_proxy_honesty(tmp_path: Path):
    data_dir = tmp_path / "data"
    # Nested Binance archive/futures_um/<SYM>/1h/*.zip layout
    for sym, base_px in (("BTCUSDT", 90000.0), ("ETHUSDT", 3000.0)):
        zdir = data_dir / "archive" / "futures_um" / sym / "1h"
        zdir.mkdir(parents=True, exist_ok=True)
        zpath = zdir / f"{sym}-1h-2026-11.zip"
        buf = io.StringIO()
        start_dt = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        for day_i in range(30):
            ts_ms = int((start_dt + timedelta(days=day_i)).timestamp() * 1000)
            px = base_px * (1.0 + 0.002 * day_i)
            buf.write(f"{ts_ms},{px},{px},{px},{px},100,0,100000\n")
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr(f"{sym}-1h-2026-11.csv", buf.getvalue())

    # Cutoff at 2026-11-20 strictly filters out 2026-11-21..30 AND zero funding invented when absent!
    panel = FBOOK.load_real_local_market_panel(data_dir, domain_hint="crypto", cutoff_day="2026-11-20")
    assert panel is not None
    assert "BTC" in panel.assets and "ETH" in panel.assets
    assert max(panel.days) == "2026-11-20"
    assert all(b.funding_rate == Decimal("0") for b in panel.bars["BTC"])

    # Proxy walk-forward ledger: verdict COLLECTING_FORWARD_PROOF, BACKTEST_PROXY_NOT_FORWARD, has_forward_record=False, live median=0
    led = FBOOK.build_forward_books_universal_ledger(
        root=REPO_ROOT, state_dir=tmp_path / "empty_state", data_dir=data_dir,
        as_of_utc="2026-11-20T00:00:00Z",
    )
    assert FBOOK.verify_forward_books_ledger(led) is True
    assert max(r["last_day"] for r in led["books"]) <= "2026-11-20"
    local_rows = [r for r in led["books"] if r["data_origin"] == FBOOK.ORIGIN_REAL_LOCAL_DATA]
    assert len(local_rows) > 0
    for row in local_rows:
        assert row["has_forward_record"] is False
        assert row["forward_verdict"] in (FBOOK.VERDICT_COLLECTING_FORWARD_PROOF, FBOOK.VERDICT_ANOMALY_FLAGGED)
        assert FBOOK.TRUTH_FLAG_BACKTEST_PROXY in row["truth_flags"]
    assert led["summary"]["median_cum_return_pct"] == "0.0000"


def test_pilot_twin_nan_inf_quarantine_and_legacy_base():
    marks = [
        {"at": "2026-11-10T22:00:00", "equity": 5050.0},
        {"at": "2026-11-10T23:30:00", "equity": float("nan")},
        {"at": "2026-11-10T23:45:00", "equity": float("inf")},
        {"at": "2026-11-10T23:50:00", "equity": -100.0},
    ]
    df = PT.daily_closes(marks, pd.Timestamp("2026-11-10"), 5000.0, pd.Timestamp("2026-11-11T01:00:00"))
    assert len(df) == 1
    assert df.iloc[0]["equity"] == pytest.approx(5050.0)
    assert df.iloc[0]["net"] == pytest.approx(0.01)

    # Wave 61: a non-finite / non-positive base still fails closed; base=None is the explicit "no starting equity" mode the
    # comparison series in summarise() use, and leaves the first close unscored (NaN) instead of inventing a return.
    for bad in (float("nan"), float("inf"), 0.0, -1.0):
        with pytest.raises(ValueError):
            PT.daily_closes(marks, pd.Timestamp("2026-11-10"), bad, pd.Timestamp("2026-11-11T01:00:00"))
    nob = PT.daily_closes(marks, pd.Timestamp("2026-11-10"), None, pd.Timestamp("2026-11-11T01:00:00"))
    assert len(nob) == 1 and nob.iloc[0]["equity"] == pytest.approx(5050.0) and pd.isna(nob.iloc[0]["net"])

    # Legacy start_rec cap_usd preserved honestly even under small cap drift
    assert PT.resolve_initial_equity(marks, {"cap_usd": 5000.0}, 5500.0) == 5000.0
    assert PT.initial_equity_source(marks, {"cap_usd": 5000.0}, 5500.0) == "legacy_start_record_base"


def test_live_edge_paper_trader_divergent_mark_quarantine_and_funding_settlement(tmp_path: Path):
    # Pre-seed an open directional position + run tick with a 50% divergent mark spike -> quarantined, no fake exit!
    book_dir = tmp_path / "state" / "paper" / "live_edge_book"
    book_dir.mkdir(parents=True, exist_ok=True)
    _write_json(book_dir / "book_state.json", {
        "schema_version": LEPT.SCHEMA_VERSION,
        "live_order_capable": False,
        "starting_equity_usd": "100000.00",
        "realized_pnl_usd": "0.00",
        "accrued_funding_usd": "0.00",
        "total_fees_usd": "6.50",
        "extracted_profit_vault_usd": "0.00",
        "fills_total": 1, "wins": 0, "losses": 0,
        "partial_harvests_count": 0, "total_closed_trades_count": 0,
        "as_of_utc": "2026-12-02T05:00:00Z",  # earlier than position open!
        "open_positions": [{
            "position_id": "pos-1", "vector": "HL_EXTREME_FUNDING_CARRY", "venue": "hyperliquid",
            "symbol": "ETH", "side": "short", "notional_usd": "10000.00",
            "entry_fill_px": "3000.0", "mark_px": "3000.0", "qty": "3.333333",
            "one_way_cost_bp": 6.5, "entry_fee_usd": "6.50", "funding_earned_usd": "0.00",
            "opened_utc": "2026-12-02T09:30:00Z",
        }],
        "closed_trades": [],
    })
    res = LEPT.run_live_edge_book_tick(
        tmp_path,
        edge_scan={"opportunities": []},
        router_plan={"sleeves": []},
        now_utc=datetime(2026, 12, 2, 10, 5, 0, tzinfo=timezone.utc),
        fetch_live_prices=False,
        live_marks={"ETH": {"mark_px": Decimal("1000.0"), "oracle_px": Decimal("3000.0"), "funding_ann_pct": Decimal("87.60")}},
    )
    eth_pos = next(p for p in res["open_positions"] if p["position_id"] == "pos-1")
    assert eth_pos["mark_quarantined"] is True
    assert Decimal(eth_pos["mark_px"]) == Decimal("3000.0")
    # Only 1 hourly settlement crossed since 09:30 (10:00), NOT 5 from prev_dt=05:00!
    assert Decimal(eth_pos["funding_earned_usd"]) == Decimal("1.00")
    ledger_lines = (book_dir / "trades_ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
    funding_events = [json.loads(line) for line in ledger_lines if json.loads(line).get("event") == "FUNDING_SETTLEMENT"]
    assert len(funding_events) == 1
    assert funding_events[0]["settled_through_utc"] == "2026-12-02T10:00:00Z"
    assert funding_events[0]["settlements_hours"] == 1


def test_hl_shadow_missing_days_and_nonfinite_preserved():
    idx = pd.date_range("2026-09-01", periods=90, freq="D")
    s = pd.Series([0.0005] * 90, index=idx)
    s.iloc[10] = float("nan")
    g = HS.hedged_carry_glitch_guard(s)
    assert g["data_integrity"] == HS.DATA_INTEGRITY_MISSING
    assert g["missing_days_count"] == 1
    assert len(g["missing_days"]) == 1
    v = HS.verdict_floor(s)
    assert v["verdict"] != "CANDIDATE"

    s_inf = s.copy()
    s_inf.iloc[20] = float("inf")
    g_inf = HS.hedged_carry_glitch_guard(s_inf)
    assert g_inf["data_integrity"] == HS.DATA_INTEGRITY_POISONED
    json.dumps(g_inf, allow_nan=False)  # must be strictly RFC-8259 JSON safe!


def test_max_profit_live_blueprint_offline_no_data_when_empty(tmp_path: Path):
    mp = MPB.build_max_profit_live_blueprint(tmp_path, write=False)
    engines = [e for g in mp["groups"] for e in g["engines"]]
    assert len(engines) == 12
    assert all(e["status"] == "OFFLINE" for e in engines)
    blob = json.dumps(mp)
    for forbidden in ("LIVE_TESTNET_ACTIVE", "Live on Testnet stack_core", "ACE +4939%", "APT/BCH/BNB", "OI_CROWDING_SQUEEZE +$121"):
        assert forbidden not in blob


def test_benchmark_certifier_unprovided_attestations_conditional():
    rets = BC._deterministic_preview_returns("unatt", 730, target_ann_return=0.28, target_ann_vol=0.11, tail_shock_scale=0.9)
    # W62 F7: at the raw registry N=320 this 2-year Sharpe ~2.5 fails the DSR > 0.90 gate outright (hard fail,
    # not a cap). W66 (R-197): a declared n_trials below the registry is refused, so the attestation-cap path below
    # is exercised with a 4-year record that clears the DSR gate at the full registry count.
    raw_rep = BC.certify_strategy_or_stack(BC.StrategyBenchmarkInput(strategy_id="unattested", returns=rets, holdout_sharpe=1.5))
    assert raw_rep.verdict == "FAIL"
    assert any("below the 0.90 gate" in r for r in raw_rep.hard_fail_reasons)
    with pytest.raises(ValueError, match="REGISTRY_TRIALS"):
        BC.StrategyBenchmarkInput(strategy_id="unattested", returns=rets, holdout_sharpe=1.5, n_trials=1)
    rets = BC._deterministic_preview_returns("unatt", 1460, target_ann_return=0.36, target_ann_vol=0.10, tail_shock_scale=0.6)
    inp = BC.StrategyBenchmarkInput(strategy_id="unattested", returns=rets, holdout_sharpe=1.5)
    assert inp.pbo is None and inp.lookahead_shuffle_passed is None and inp.kill_switch_verified is None
    rep = BC.certify_strategy_or_stack(inp)
    assert rep.verdict == "CONDITIONAL"
    by_id = {p.pillar_id: p for p in rep.pillar_scores}
    for pid in (
        "causal_integrity", "execution_cost_resilience", "dsr_pbo_discipline",
        "oms_kill_switch_safety", "data_freshness_fail_closed", "cryptographic_auditability",
    ):
        # the 4-year Sharpe-3.6 record also trips the high-Sharpe rule (PBO unverified), which scores pillar 7 lower
        if pid == "dsr_pbo_discipline":
            assert by_id[pid].status != "PASS" and by_id[pid].conditional_cap is True, pid
            assert by_id[pid].metrics["high_sharpe_skepticism_triggered"] is True
        else:
            assert by_id[pid].status == "CONDITIONAL", pid
        assert any("UNVERIFIED_ATTESTATION" in f for f in by_id[pid].findings), pid


def test_evga_rejects_synthetic_wave50_pillar_book(tmp_path: Path):
    st = tmp_path / "state"
    syn_book = LAKE.build_p02_h1_fresh_grid_book(tmp_path / "empty_data", now_ms=BASE_NOW_MS)
    assert syn_book["overall_verdict"] == LAKE.VERDICT_SYNTHETIC
    _write_json(st / "p02_h1_fresh_grid_book.json", syn_book)
    assert EVGA._wave50_pillar_book_sealed(st, "p02_h1_fresh_grid_book.json") is False


def test_portfolio_blender_default_n_trials_is_registry_trials():
    s = pd.Series([0.001, 0.002, -0.0005, 0.0015, 0.0008] * 10)
    rep = PB.validate_strategy(s)
    assert rep["n_trials"] == REGISTRY_TRIALS


def test_binance_funding_does_not_cache_partial_on_http_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _make_zip_bytes(ts_ms: int, rate: float) -> bytes:
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, "w") as zf:
            zf.writestr("f.csv", f"calc_time,last_funding_rate\n{ts_ms},{rate}\n")
        return bio.getvalue()

    def _fake_get_503(url: str, *a, **kw) -> bytes:
        if "2026-10" in url:
            return _make_zip_bytes(1790812800000, 0.0001)
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(FUNDING, "_get", _fake_get_503)
    res_partial = FUNDING.binance_funding("BTCUSDT", ["2026-10", "2026-11"], cache_dir=str(tmp_path))
    assert len(res_partial) == 1
    assert not (tmp_path / "binance_BTCUSDT.parquet").exists()

    def _fake_get_404(url: str, *a, **kw) -> bytes:
        if "2026-10" in url:
            return _make_zip_bytes(1790812800000, 0.0001)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(FUNDING, "_get", _fake_get_404)
    res_404 = FUNDING.binance_funding("ETHUSDT", ["2026-10", "2026-11"], cache_dir=str(tmp_path))
    assert len(res_404) == 1
    assert (tmp_path / "binance_ETHUSDT.parquet").exists()


# ===========================================================================
# 5. Operational CLI, Rust N-API Reporting & Fast Refresh Outage Safety
# ===========================================================================
def test_zero_collateral_readiness_requires_node_napi_loaded(tmp_path: Path):
    base_docs = {
        "fleet_live_audit": {
            "rust_hot_path": {
                "active_rust_kernels_count": 13, "total_kernels_count": 13, "hot_path_wired": True,
                "solana_amm_active_count": 5, "multichain_amm_active_count": 5,
                "node_napi_loaded": False,
                "kernel_groups": {"multichain_amm": {"mc_sui_deepbook_clob": "rust"}},
            },
        },
        "solana_speed_stack": {}, "venue_measurements": {}, "sui_ptb_engine": {},
        "felix_cdp_watcher": {}, "firepit_preliq_evc": {}, "multichain_mev_venues": {},
        "zero_cap_meta_orchestrator": {},
    }
    ev_off = ZCG._atomic_evidence(tmp_path, base_docs)
    assert ev_off[2]["deepbook_v3_rust_active"] is False
    assert ev_off[1]["solana_amm_active_kernels"] == 0

    docs_on = copy.deepcopy(base_docs)
    docs_on["fleet_live_audit"]["rust_hot_path"]["node_napi_loaded"] = True
    ev_on = ZCG._atomic_evidence(tmp_path, docs_on)
    assert ev_on[2]["deepbook_v3_rust_active"] is True
    assert ev_on[1]["solana_amm_active_kernels"] == 5


def test_fast_public_refresh_persists_outage_and_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _fail_collect(out_dir, probe_now_ms, timeout_s, rec_t, ven_t, *, feeds=None, fast=True):
        return {}, {}, {}, {}, {k: "NETWORK_OUTAGE" for k in REFRESH.FAST_PUBLIC_FEEDS}

    monkeypatch.setattr(REFRESH, "_collect_public_feeds", _fail_collect)
    st = tmp_path / "state"
    rc = REFRESH.main(["--fast-public-only", "--state-dir", str(st), "--root", str(REPO_ROOT), "--now-ms", str(BASE_NOW_MS)])
    assert rc == 2
    status_path = st / "fast_public_refresh_status.json"
    assert status_path.is_file()
    saved = json.loads(status_path.read_text(encoding="utf-8"))
    assert saved["ok"] is False and saved["status"] == "TOTAL_OUTAGE" and saved["refreshed_count"] == 0


def test_rust_build_min_rust_and_funding_monitor_cli(tmp_path: Path):
    assert RB.MIN_RUST == (1, 88)
    assert FM.main(["--input", str(tmp_path / "missing.csv"), "--json"]) == 2

    ok_csv = _write(tmp_path / "ok.csv", "expected,realized\n" + "0.0002,0.00019\n" * 7)
    assert FM.main(["--input", str(ok_csv)]) == 0

    bad_csv = _write(tmp_path / "bad.csv", "expected,realized\n" + "0.0002,0.00005\n" * 7)
    assert FM.main(["--input", str(bad_csv)]) == 2
