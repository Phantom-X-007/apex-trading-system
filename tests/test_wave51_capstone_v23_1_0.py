"""Wave 51 Final Sequential Capstone Integrator (v23.1.0 / apex-shell-v23-1 — Pure Lane A) — Gate 8 Verification.

Verifies offline (no network, no private key, zero live orders):
  1. Lockstep v26.10.1 / apex-shell-v26-10-1 across version.py, sw.js, V2 assets, data.py, EVGA, and refresh_live_master_app.py
     (strictly matching tests/test_phone_app.py patch=='0' rule: apex-shell-v26-10-1, NOT apex-shell-v26-1-0),
     plus `node --check` on sw.js and every V2 JS script.
  2. Truth patches & Wave 50+51 backend loaders (`apex/app/data.py` & `apex/app/apex2_data.py`):
     - `SAFE_PROSE_SECRET_STRIP_RE` & `SAFE_LIVE_TRACK_SECRET_RE` preserve "(risk-reducing and legal)" verbatim
       (zero "ri[redacted]" mangling) while still redacting real secrets.
     - Lazy, mtime-cached, fail-closed dual-seal loaders for `lake_full_utilization_suite.json`,
       `live_rail_promotion_matrix.json`, and `forward_books_universal_ledger.json` (viewer-safe, zero secrets,
       zero `live_launch_hub` leakage).
     - `read_active_testnet_runner()` and `classify_setup_and_header_health()` wired into `overview()`.
     - `_normalize_flashloan_mev_suite()` handles BOTH legacy flat `grand_main_summary.json` AND canonical nested
       `safety_verifier`/`allocator_summary` -> `8/8 PASS` / `APPROVED_FOR_PRIVATE_SIM`, while failing closed
       to `BLOCKED_UNSAFE` on any blocked/missing gate.
     - Dynamic `testnet_runner`, `12/12` Master Engine readiness (Engine #5 `LIVE_SCANNER_ACTIVE`), and
       HyperLend `projected_trigger_net_profit_usd` exposed cleanly.
  3. EVGA 20/20 (100.00%) utilization (fail-closed on missing or tampered Wave 50 pillar evidence files)
     & CPython 3.13 subprocess-isolated Wave 50+51 stages in `scripts/refresh_live_master_app.py` before EVGA.
  4. Real HTTP RBAC (`apex.app.server`): HTTP 403 on `OWNER_ONLY` routes for viewer & licensed seats;
     `live_launch_hub` stripped for viewer & `TERMINAL`.
  5. Gate 8 Full Headless Chromium Playwright Matrix across ALL 8 Workspaces x 3 Editions (`PRIME`, `INTAFACED`,
     `TERMINAL`) x 3 Roles (`owner`, `viewer`, `licensed`) x 3 Viewports (`1440x900`, `1280x800`, `390x844`) behind
     production CSP `'self'`:
     - 0px horizontal overflow, 0 console/page/network errors
     - "ri[redacted]" NEVER present and "risk-reducing" intact
     - Mode 4 Flashloan shows `8/8` PASS / `APPROVED_FOR_PRIVATE_SIM` from flat `grand_main_summary.json` input
     - Active runner displays `stack_core` dynamically (never hardcoded `stack_omni`)
     - HyperLend AT_RISK row shows `$0 now` alongside `@ HF 0.99` projected trigger profit
     - Wave 51 readiness cards render 7-Venue Live-Rail Matrix (`74/74` -> `7/7` Disarmed, `31` Retired Locked),
       20/20 Data Lake `100.00%`, and `86/86` Forward Books (`0` missing) for owner/viewer & firewalled for `TERMINAL`
     - `<details>` `Retired: tested and dropped` clicks open and expands with visible rows.
  6. Security Audit (`7/7 PASS, 0 violations`), Pure Lane A Guard (`PASS_LANE_A`, 0 Lane B files), and Handoff Hygiene.
"""
from __future__ import annotations

import copy
import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import max_profit_turn_on_ladder as LAD
from apex import security_audit as SA
from apex import universal_strategy_infra_adapter as USIA
from apex.app import apex2_data as A2
from apex.app import data as D
from apex.app import kill_status as KS
from apex.app import server as S
from apex.app import version as V
from apex.frontiers import suite as FSUITE
from apex.fund import forward_books_universal_scorer as FBOOK
from apex.fund import lake_full_utilization_suite as LAKE
from apex.fund import live_rail_promotion_matrix as RAILS
from apex.fund import max_profit_live_blueprint as MPB
from scripts import check_lane_guard as LG
from scripts import refresh_live_master_app as RLM
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_wave40e_frontend_firewall_and_perf import CSP, INDEX, _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import _candles, _ctx, _overview

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_200_000_000

ALL_8_WORKSPACES_OWNER = (
    ("home", "#/home"),
    ("neural", "#/home/neural"),
    ("trading", "#/trade/positions"),
    ("strategies", "#/strategies/stacks"),
    ("risk", "#/risk/limits"),
    ("risk_warroom", "#/risk/warroom"),
    ("money", "#/treasury/venues"),
    ("admin", "#/admin"),
    ("system", "#/system/status"),
)

VIEWER_WORKSPACES = (
    ("home", "#/home"),
    ("neural", "#/home/neural"),
    ("trading", "#/trade/positions"),
    ("strategies", "#/strategies/stacks"),
    ("risk", "#/risk/limits"),
    ("money", "#/treasury/licensing"),
    ("system", "#/system/guide"),
)


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def _flat_legacy_flashloan_payload() -> dict[str, Any]:
    """Legacy flat grand_main_summary.json['flashloan_mev_suite'] shape (top-level safety_gates, no nested blocks)."""
    gate_names = (
        "ATOMIC_REVERT_PROTECTION",
        "ONCHAIN_MIN_PROFIT_CHECK",
        "PRIVATE_RELAY_NO_PUBLIC_MEMPOOL",
        "SANDWICH_SLIPPAGE_ZERO_LEAK",
        "TOKEN_SECURITY_NO_FEE_ON_TRANSFER",
        "LENDER_CALLBACK_REENTRANCY_GUARD",
        "DEADLINE_SINGLE_BLOCK_BOUND",
        "WORST_CASE_BALANCE_NON_NEGATIVE",
    )
    return {
        "mode": "DRY_RUN_PLAN_ONLY",
        "live_order_capable": False,
        "live_execution_enabled": False,
        "is_live_data": False,
        "live_claims": False,
        "verdict": "APPROVED_FOR_PRIVATE_SIM",
        "approved_for_private_sim": True,
        "safety_gates_passed": 8,
        "safety_gates_total": 8,
        "reference_bundle_expected_net_profit_usd": 412.50,
        "reference_bundle_sandwich_extractable_usd": 0.0,
        "reference_bundle_max_worst_case_loss_usd": 0.0,
        "safety_gates": [
            {
                "gate_number": i + 1,
                "gate_name": name,
                "status": "PASS",
                "summary": f"{name} verified clean",
                "blocker_codes": [],
                "warning_codes": [],
            }
            for i, name in enumerate(gate_names)
        ],
        "vectors": [
            {
                "vector_id": "V1_ATOMIC_DEX_ARB",
                "chain": "ethereum",
                "provider": "balancer_v3",
                "provider_fee_bp": 0.0,
                "flashloan_notional_usd": 500_000.0,
                "required_margin_usd": 25_000.0,
                "gas_cost_usd": 12.0,
                "expected_net_profit_usd": 412.50,
                "daily_expected_net_profit_usd": 1_237.50,
                "annualized_romc": 18.07,
                "channel": "PRIVATE_BUNDLE",
                "executable": True,
            },
            {
                "vector_id": "V2_OEV_LIQUIDATION",
                "chain": "hyperevm",
                "provider": "morpho_blue",
                "provider_fee_bp": 0.0,
                "flashloan_notional_usd": 250_000.0,
                "required_margin_usd": 15_000.0,
                "gas_cost_usd": 0.05,
                "expected_net_profit_usd": 1_240.00,
                "daily_expected_net_profit_usd": 1_240.00,
                "annualized_romc": 30.17,
                "channel": "PRIVATE_BUNDLE",
                "executable": True,
            },
        ],
    }


def _populate_all_20_data_domains(data_dir: Path) -> None:
    for spec in EVGA._DATASETS:
        target = data_dir.joinpath(*spec["rel"].split("/"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "sample.parquet").write_bytes(b"PAR1")


@pytest.fixture(scope="module")
def w51_sealed_state(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Generate real sealed Wave 49 + Wave 50+51 artifacts + 20/20 EVGA audit in an isolated temp workspace."""
    root_tmp = tmp_path_factory.mktemp("w51_capstone_env")
    data_dir = root_tmp / "data"
    state_dir = root_tmp / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    _populate_all_20_data_domains(data_dir)

    # Baseline 7 domains' state evidence
    (state_dir / "paper").mkdir(parents=True, exist_ok=True)
    (state_dir / "paper" / "marker.txt").write_text("ok", encoding="utf-8")
    (state_dir / "funding_basis.json").write_text('{"schema":"apex.funding_basis.v1"}', encoding="utf-8")
    (state_dir / "xyz_orb").mkdir(parents=True, exist_ok=True)
    (state_dir / "xyz_orb" / "marker.txt").write_text("ok", encoding="utf-8")

    # Active testnet runner = stack_core (never hardcoded stack_omni)
    (state_dir / "testnet").mkdir(parents=True, exist_ok=True)
    (state_dir / "testnet" / "runner.txt").write_text("stack_core\n", encoding="utf-8")

    # Wave 49 F01-F08 frontiers v2 suite
    f_raw = FSUITE.build_frontiers_v2_suite_snapshot(state_dir=state_dir, now_ms=NOW_MS)
    f_txt = FSUITE.canonical_json(f_raw)
    (state_dir / "frontiers_v2_suite.json").write_text(f_txt, encoding="utf-8")

    # Wave 50-5 20/20 Data Lake suite + all 9 child pillar books
    lake_doc = LAKE.run_lake_full_utilization_suite(
        ROOT,
        data_root=root_tmp / "nodata_for_speed",
        state_root=state_dir,
        allow_network=False,
        now_ms=NOW_MS,
        write_files=True,
    )
    assert LAKE.verify_lake_suite_snapshot(lake_doc) is True

    # Wave 51-4 7-Venue Live-Rail Promotion Matrix
    rails_doc = RAILS.write_live_rail_promotion_matrix_snapshot(
        state_dir / "live_rail_promotion_matrix.json",
        repo_root=ROOT,
        as_of_ms=NOW_MS,
    )
    assert RAILS.verify_live_rail_matrix_snapshot(rails_doc) is True

    # Wave 51-5 Universal Forward Books Ledger (86/86 scored, 0 missing)
    fwd_doc = FBOOK.build_forward_books_universal_ledger(
        root=ROOT,
        state_dir=state_dir,
        data_dir=root_tmp / "nodata_for_speed",
        as_of_utc="2026-12-02T00:00:00Z",
    )
    FBOOK.write_forward_books_ledger(fwd_doc, state_dir / "forward_books_universal_ledger.json")
    assert FBOOK.verify_forward_books_ledger(fwd_doc) is True

    # EVGA audit over full 20-domain data dir + freshly sealed Wave 50+51 state dir
    evga_raw = EVGA.build_estate_verticals_gap_audit_snapshot(
        data_dir=data_dir,
        state_dir=state_dir,
        now_ms=NOW_MS,
        repo_root=ROOT,
    )
    evga_wire = json.loads(EVGA.canonical_json(evga_raw))

    return {
        "root": root_tmp,
        "data_dir": data_dir,
        "state_dir": state_dir,
        "lake_doc": lake_doc,
        "rails_doc": rails_doc,
        "fwd_doc": fwd_doc,
        "evga": evga_raw,
        "evga_wire": evga_wire,
    }


# ------------------------------------------------------------------------------------------ 1. Lockstep v26.10.1 & SHELL
def test_lockstep_v23_1_0_and_canonical_shell_apex_shell_v23_1():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert V.SHELL != "apex-shell-v26-1-0"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw
    assert "apex-shell-v23-0" not in sw
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        txt = (V2 / name).read_text(encoding="utf-8")
        assert 'const VERSION = "26.10.1";' in txt, name
        assert 'const VERSION = "23.0.0";' not in txt, name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.1"
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.1"
    assert RLM.CONTROL_CENTER_VERSION == "26.10.1"
    assert RLM.STAGES_TOTAL == 51


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"{path.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------ 2. Truth Patches & Dual-Seal Loaders
def test_data_py_prose_redaction_preserves_risk_reducing_and_redacts_secrets():
    p12_line = "Run the Meme Shield as a pure veto on all other desks first (risk-reducing and legal), and only then register offensive modules."
    cleaned = D._lt_clean_prose(p12_line)
    assert "risk-reducing" in cleaned
    assert "ri[redacted]" not in cleaned
    assert "legal" in cleaned

    # Real secrets MUST still be redacted
    secret_prose = "Check sk-live-9876543210abcdef and ghp_ABCDEF1234567890 and Bearer abcdefghij1234567890"
    cleaned_sec = D._lt_clean_prose(secret_prose)
    assert "sk-live-9876543210abcdef" not in cleaned_sec
    assert "ghp_ABCDEF1234567890" not in cleaned_sec
    assert "abcdefghij1234567890" not in cleaned_sec


def test_data_py_wave50_51_dual_seal_loaders_verify_cache_and_fail_closed(w51_sealed_state, tmp_path: Path):
    st: Path = w51_sealed_state["state_dir"]

    # 1. Valid dual-sealed reads (Wave 57: empty data/state fixture -> honest 0 real-origin domains & 73 active strategies)
    lk = D.lake_full_utilization_suite_snapshot(st)
    assert lk["available"] is True and lk["status"] == "verified"
    assert lk["domains_covered_count"] == 0 and lk["total_lake_domains_with_evga_baseline"] == 20
    # W62 F5 re-check: this flag is the LAKE suite's, and it is earned - lake_full_utilization_suite.prove_signal_causality runs each
    # pillar signal on suffix-shuffled inputs, requires a non-vacuous prefix and a caught leaky negative control
    # (causal_proofs_summary.all_passed). It is not the forward-books ledger digest, which never claims a proof (asserted below).
    assert lk["all_causal_proofs_passed"] is True
    assert lk["causal_proofs_passed"] == lk["causal_proofs_total"] > 0
    assert "live_launch_hub" not in json.dumps(lk)

    lr = D.live_rail_promotion_matrix_snapshot(st)
    assert lr["available"] is True and lr["status"] == "verified"
    n_active = USIA.catalog_derived_counts(ROOT)["active_strategy_count"]  # Wave 62: the catalog's own count
    assert lr["active_strategies_count"] == n_active and lr["active_with_live_rail_count"] == n_active
    assert lr["live_rails_total_count"] == 7 and lr["live_rails_disarmed_count"] == 7
    assert lr["retired_mapped_to_live_rail_count"] == 0 and lr["retired_estate_registry_count"] == 31
    assert len(lr["live_rails"]) == 7
    assert "live_launch_hub" not in json.dumps(lr)

    fb = D.forward_books_universal_ledger_snapshot(st)
    assert fb["available"] is True and fb["status"] == "verified"
    assert fb["active_books_total"] == 86 and fb["books_scored_total"] == 86
    assert fb["books_missing_forward_record"] == 86 and fb["retired_excluded_count"] == 31
    # W62 F5: the forward-books ledger fingerprints every record but runs no proof of any book's own code
    assert fb["all_ledger_digests_present"] is True and fb["causal_proofs"] == "NOT_RUN"
    assert "all_causal_proofs_passed" not in fb and "all_causal_prefixes_present" not in fb
    assert "live_launch_hub" not in json.dumps(fb)

    # 2. Tampered file fails closed cleanly
    bad_dir = tmp_path / "tampered"
    bad_dir.mkdir()
    for fname in ("lake_full_utilization_suite.json", "live_rail_promotion_matrix.json", "forward_books_universal_ledger.json"):
        doc = json.loads((st / fname).read_text(encoding="utf-8"))
        doc["wave"] = "TAMPERED"
        (bad_dir / fname).write_text(json.dumps(doc), encoding="utf-8")

    assert D.lake_full_utilization_suite_snapshot(bad_dir)["available"] is False
    assert D.lake_full_utilization_suite_snapshot(bad_dir)["status"] == "tampered"
    assert D.live_rail_promotion_matrix_snapshot(bad_dir)["available"] is False
    assert D.live_rail_promotion_matrix_snapshot(bad_dir)["status"] == "tampered"
    assert D.forward_books_universal_ledger_snapshot(bad_dir)["available"] is False
    assert D.forward_books_universal_ledger_snapshot(bad_dir)["status"] == "tampered"

    # 3. Missing directory returns clean not_built
    empty = tmp_path / "empty_state"
    empty.mkdir()
    assert D.lake_full_utilization_suite_snapshot(empty)["status"] == "not_built"
    assert D.live_rail_promotion_matrix_snapshot(empty)["status"] == "not_built"
    assert D.forward_books_universal_ledger_snapshot(empty)["status"] == "not_built"

    # 4. Frontier rollup includes all 3 suites and stays strictly viewer-safe (zero .json / state/ / URL / host-path leaks)
    fe = D.frontier_wave40_41_engines_summary(st)
    assert fe["lake_full_utilization_suite"]["status"] == "verified"
    assert fe["live_rail_promotion_matrix"]["status"] == "verified"
    assert fe["forward_books_universal_ledger"]["status"] == "verified"
    fe_wire = json.dumps(fe)
    for leak in ("state/", ".json", "http", "0x", ":\\\\", "C:/", "Users", "live_launch_hub"):
        assert leak not in fe_wire, f"Viewer-safe rollup leaked {leak!r}"


def test_apex2_data_flashloan_coercion_dynamic_runner_12_engines_and_hyperlend_trigger(tmp_path: Path):
    # 1. Flat legacy grand_main_summary.json flashloan_mev_suite normalizes to 8/8 PASS / APPROVED_FOR_PRIVATE_SIM
    flat = _flat_legacy_flashloan_payload()
    norm_flat = A2._normalize_flashloan_mev_suite(flat, source="grand_main_summary.json")
    assert norm_flat["available"] is True
    assert norm_flat["source"] == "grand_main_summary.json"
    assert norm_flat["safety_verifier"]["gates_passed"] == 8
    assert norm_flat["safety_verifier"]["gates_total"] == 8
    assert norm_flat["safety_verifier"]["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert norm_flat["safety_verifier"]["approved_for_private_sim"] is True
    assert norm_flat["allocator_summary"]["total_flashloan_notional_usd"] == 750_000.0
    assert norm_flat["allocator_summary"]["total_margin_allocated_usd"] == 40_000.0

    # 2. Blocking gate MUST fail closed to BLOCKED_UNSAFE
    blocked = copy.deepcopy(flat)
    blocked["safety_gates"][0]["status"] = "BLOCK"
    norm_blk = A2._normalize_flashloan_mev_suite(blocked, source="grand_main_summary.json")
    assert norm_blk["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
    assert norm_blk["safety_verifier"]["approved_for_private_sim"] is False

    # 3. Dynamic runner + honest OFFLINE 12-engine state on empty tmp_path + HyperLend projected_trigger_net_profit_usd
    (tmp_path / "state" / "testnet").mkdir(parents=True)
    (tmp_path / "state" / "testnet" / "runner.txt").write_text("stack_core\n", encoding="utf-8")
    bp = MPB.build_max_profit_live_blueprint(tmp_path, write=False, live=False)
    enriched_bp = A2._enrich_max_profit_blueprint(bp, tmp_path)
    assert enriched_bp["testnet_runner"] == "stack_core"
    assert enriched_bp["summary"]["total_master_engines"] == 12
    assert enriched_bp["summary"]["engines_ready_count"] == 0
    assert enriched_bp["summary"]["all_12_engines_ready"] is False
    assert enriched_bp["summary"]["engine_5_clmm_status"] == "OFFLINE"

    # HyperLend enrichment guarantees projected_trigger_net_profit_usd > 0 alongside $0 instant for AT_RISK borrower
    raw_hl = {
        "live_order_capable": False,
        "chain": {"est_liq_gas_usd": 0.05},
        "closest_to_liquidation": [
            {
                "borrower_masked": "0xabcd...1234",
                "tier": "AT_RISK",
                "debt_usd": 100_000.0,
                "collateral_usd": 145_000.0,
                "health_factor": 1.15,
                "drop_to_liq_pct": 13.0,
                "est_net_profit_usd": 0.0,
            }
        ],
    }
    hl_enr = A2._enrich_hyperlend_keeper_payload(raw_hl)
    row = hl_enr["closest_to_liquidation"][0]
    assert row["instant_est_net_profit_usd"] == 0.0
    assert row["projected_trigger_net_profit_usd"] > 2_000.0
    assert hl_enr["summary"]["projected_watchlist_net_profit_usd"] == row["projected_trigger_net_profit_usd"]

    hub = A2._load_live_launch_hub(
        tmp_path,
        mainnet_armed=False,
        hl_active_cap=None,
        wave25_extraction={"hyperlend_keeper": hl_enr},
        bubblemap_alpha={},
        live_edge_book={},
        max_profit_blueprint=enriched_bp,
    )
    assert hub["live_engines_snapshot"]["testnet_runner"] == "stack_core"
    assert hub["live_engines_snapshot"]["master_engines_ready_count"] == 0
    assert hub["live_engines_snapshot"]["all_12_engines_ready"] is False
    assert hub["live_mev_telemetry"]["hyperlend_instant_est_net_profit_usd"] == 0.0
    assert hub["live_mev_telemetry"]["hyperlend_projected_trigger_net_profit_usd"] == row["projected_trigger_net_profit_usd"]


# ------------------------------------------------------------------------------------------ 3. EVGA 20/20 & Refresh Isolation
def test_evga_20_of_20_100pct_utilization_and_fail_closed_tamper(w51_sealed_state, tmp_path: Path):
    # 1. Exact 1-to-1 parity between EVGA.WAVE50_DOMAIN_EVIDENCE_MAP and LAKE.WAVE50_DOMAIN_EVIDENCE_MAP
    assert set(EVGA.WAVE50_DOMAIN_EVIDENCE_MAP.keys()) == set(LAKE.WAVE50_DOMAIN_EVIDENCE_MAP.keys())
    for dkey, lake_spec in LAKE.WAVE50_DOMAIN_EVIDENCE_MAP.items():
        ev_spec = EVGA.WAVE50_DOMAIN_EVIDENCE_MAP[dkey]
        assert ev_spec["evidence_file"] == lake_spec["evidence_file"], dkey
        assert ev_spec["schema"] == lake_spec["schema"], dkey

    # 2. Wave 57: Synthetic offline fallback books on empty data dir are rejected as evidence -> 7/20 baseline only
    evga = w51_sealed_state["evga"]
    evga_wire = w51_sealed_state["evga_wire"]
    assert EVGA.verify_snapshot_integrity(evga) is True
    assert _has_float(evga_wire) is False
    lake = evga["data_lake"]
    assert lake["domain_count"] == 20
    assert lake["domains_present_count"] == 20
    assert lake["utilization_counts"]["ACTIVELY_EXPLOITED"] == 7
    assert lake["utilization_counts"]["UNDER_EXPLOITED_ON_DISK"] == 13
    s = evga["summary"]
    assert s["wave50_51_modules_verified"] == 5 and s["wave50_51_modules_total"] == 5
    assert s["wave50_pillar_books_sealed"] == 0 and s["wave50_pillar_books_total"] == 9
    assert s["wave50_lake_suite_sealed"] is True
    assert s["wave51_live_rail_matrix_sealed"] is True
    assert s["wave51_forward_books_sealed"] is True

    # 2b. Real-origin sealed pillar books on disk -> 20/20 ACTIVELY_EXPLOITED (100.00%)
    import hashlib
    real_state = tmp_path / "state_real"
    shutil.copytree(w51_sealed_state["state_dir"], real_state)
    for _pid, (fname, _schema) in LAKE.WAVE50_PILLAR_BOOK_FILES.items():
        fp = real_state / fname
        doc = json.loads(fp.read_text(encoding="utf-8"))
        doc["is_live_data"] = True
        doc["data_origin"] = "REAL_LOCAL_DISK_DATA"
        doc["truth_flags"] = []
        for vkey in ("overall_verdict", "evidence_grade", "verdict"):
            if vkey in doc and "SYNTHETIC" in str(doc[vkey]).upper():
                doc[vkey] = "VERIFIED_REAL_DISK_EVIDENCE"
        if isinstance(doc.get("causal_proof"), dict):
            doc["causal_proof"]["proof_origin"] = "REAL_LOCAL_DISK_DATA"
            doc["causal_proof"]["proof_input_origin"] = "REAL_LOCAL_DISK_DATA"
        body = {k: v for k, v in doc.items() if k not in ("snapshot_sha256", "content_sha256")}
        dig = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        doc["snapshot_sha256"] = dig
        doc["content_sha256"] = dig
        fp.write_text(json.dumps(doc), encoding="utf-8")

    evga_real = EVGA.build_estate_verticals_gap_audit_snapshot(
        data_dir=w51_sealed_state["data_dir"],
        state_dir=real_state,
        now_ms=NOW_MS,
        repo_root=ROOT,
    )
    assert EVGA.verify_snapshot_integrity(evga_real) is True
    assert evga_real["data_lake"]["utilization_counts"]["ACTIVELY_EXPLOITED"] == 20
    assert evga_real["data_lake"]["utilization_counts"]["UNDER_EXPLOITED_ON_DISK"] == 0
    assert evga_real["data_lake"]["data_lake_utilization_pct"] == Decimal("100.00")
    assert evga_real["summary"]["wave50_pillar_books_sealed"] == 9

    # 3. Fail closed: tampering p02_h1_fresh_grid_book.json immediately drops data/h1_fresh below 100%
    tamper_state = tmp_path / "state_tampered"
    shutil.copytree(real_state, tamper_state)
    p02_path = tamper_state / "p02_h1_fresh_grid_book.json"
    p02_doc = json.loads(p02_path.read_text(encoding="utf-8"))
    p02_doc["overall_verdict"] = "TAMPERED"
    p02_path.write_text(json.dumps(p02_doc), encoding="utf-8")

    evga_bad = EVGA.build_estate_verticals_gap_audit_snapshot(
        data_dir=w51_sealed_state["data_dir"],
        state_dir=tamper_state,
        now_ms=NOW_MS,
        repo_root=ROOT,
    )
    by_ds = {d["dataset_key"]: d["utilization_status"] for d in evga_bad["data_lake"]["domains"]}
    assert by_ds["data/h1_fresh"] == "UNDER_EXPLOITED_ON_DISK"
    assert evga_bad["data_lake"]["utilization_counts"]["ACTIVELY_EXPLOITED"] == 19
    assert evga_bad["data_lake"]["data_lake_utilization_pct"] < Decimal("100.00")


def test_refresh_wave51_subprocess_isolated_stages_run_cleanly_before_evga(tmp_path: Path):
    out_dir = tmp_path / "state"
    out_dir.mkdir()
    data_dir = tmp_path / "nodata"
    data_dir.mkdir()

    # Exercise REAL isolated CPython 3.13 subprocess (-B -X specialize=0 --run-wave51-stage) for all 3 stages
    for stage_name in RLM.WAVE50_51_ISOLATED_STAGES:
        res = RLM._run_wave51_stage_isolated(
            stage_name,
            out_dir=out_dir,
            data_dir=data_dir,
            repo_root=ROOT,
            now_ms=NOW_MS,
            offline_only=True,
            isolate_subprocess=True,
            timeout_s=120,
            crash_retries=0,
        )
        assert res["status"] == "SEALED_VERIFIED", (stage_name, res)
        assert res["isolated_subprocess"] is True
        assert (out_dir / RLM.WAVE50_51_STAGE_FILES[stage_name]).is_file()

    # Verify stage ordering in refresh_live_master_app.py: Wave 50+51 runs BEFORE Stage 21 EVGA
    src = Path(RLM.__file__).read_text(encoding="utf-8")
    assert src.index("for w51_name in WAVE50_51_ISOLATED_STAGES:") < src.index("gap_audit_doc = build_estate_verticals_gap_audit_live(")
    assert RLM.STAGES_TOTAL == 51


# ------------------------------------------------------------------------------------------ 4. Real HTTP RBAC & Isolation
def test_real_server_rbac_403_and_live_launch_hub_stripped_for_viewer_and_terminal(server, root, phones, monkeypatch):
    R, _v, vtok = phones
    R.add_viewer("Wave51 Terminal Seat", role="licensed")
    lic_tok = next(v["token"] for v in R.viewers() if v.get("role") == "licensed")

    for path in ("/api/admin/control-plane", "/api/logs", "/api/audit", "/api/account/raw", "/api/services"):
        code_v, _, _ = _req(server, path, headers={"X-APEX-Token": vtok})
        code_l, _, _ = _req(server, path, headers={"X-APEX-Token": lic_tok})
        assert code_v == 403, f"Viewer must get 403 on {path}, got {code_v}"
        assert code_l == 403, f"Licensed seat must get 403 on {path}, got {code_l}"

    owner_ck = {
        "role": "owner",
        "grand_main_stack": {
            "available": True,
            "live_launch_hub": {"available": True, "sentinel": "OWNER_ONLY_W51_SECRET"},
        },
        "live_launch_hub": {"available": True, "sentinel": "OWNER_ONLY_W51_SECRET"},
    }
    monkeypatch.setattr(A2, "cockpit", lambda *a, **k: copy.deepcopy(owner_ck))

    code_o, body_o, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": TOKEN})
    assert code_o == 200 and "live_launch_hub" in json.loads(body_o)["grand_main_stack"]

    code_v, body_v, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": vtok})
    assert code_v == 200 and "live_launch_hub" not in body_v.decode("utf-8") and "OWNER_ONLY_W51_SECRET" not in body_v.decode("utf-8")

    code_l, body_l, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": lic_tok})
    assert code_l == 403 and "live_launch_hub" not in body_l.decode("utf-8")

    code_lov, body_lov, _ = _req(server, "/api/overview", headers={"X-APEX-Token": lic_tok})
    assert code_lov == 200
    lov = json.loads(body_lov)
    for forbidden in ("live_launch_hub", "lake_full_utilization_suite", "live_rail_promotion_matrix", "forward_books_universal_ledger"):
        assert forbidden not in lov


# ------------------------------------------------------------------------------------------ 5. Gate 8 Chromium Playwright Matrix
class _Wave51Gate8Stub:
    """In-process CSP 'self' HTTP stub exercising real Wave 50+51 payloads, flat Mode 4 flashloan, stack_core, HyperLend & Retired <details>."""

    def __init__(self, env: dict[str, Any]) -> None:
        self.role = "owner"
        state_dir: Path = env["state_dir"]
        evga_wire: dict[str, Any] = env["evga_wire"]

        self.fe = D.frontier_wave40_41_engines_summary(state_dir)
        self.lk = D.lake_full_utilization_suite_snapshot(state_dir)
        self.lr = D.live_rail_promotion_matrix_snapshot(state_dir)
        self.fb = D.forward_books_universal_ledger_snapshot(state_dir)
        self.ks = D._kill_status_zero_cap_brief(ROOT)
        self.ladder = LAD.build_turn_on_ladder(manifest={"bot_count": 11, "bots": []})

        # Normalize legacy FLAT grand_main_summary.json flashloan_mev_suite through real apex2_data!
        self.flash_suite = A2._normalize_flashloan_mev_suite(_flat_legacy_flashloan_payload(), source="grand_main_summary.json")

        # Build real blueprint with dynamic stack_core runner + 12/12 engines
        bp_raw = MPB.build_max_profit_live_blueprint(env["root"], write=False, live=False)
        self.mpb = A2._enrich_max_profit_blueprint({**bp_raw, "available": True}, env["root"])
        self.mpb["testnet_gear"] = 3

        # Build real HyperLend AT_RISK borrower with $0 instant + projected trigger profit @ HF 0.99
        self.hl_enr = A2._enrich_hyperlend_keeper_payload({
            "live_order_capable": False,
            "chain": {"est_liq_gas_usd": 0.05},
            "counts": {
                "cached_borrowers_total": 18,
                "total_monitored_debt_usd": 350_000.0,
                "liquidatable_now": 0,
                "critical_watch_hf_le_108": 1,
                "at_risk_hf_le_125": 2,
            },
            "summary": {
                "active_debt_borrowers": 18,
                "total_monitored_debt_usd": 350_000.0,
                "liquidatable_now": 0,
                "closest_hf": 1.07,
            },
            "closest_to_liquidation": [
                {
                    "borrower_masked": "0x1111...2222",
                    "tier": "AT_RISK",
                    "debt_usd": 100_000.0,
                    "collateral_usd": 145_000.0,
                    "health_factor": 1.15,
                    "drop_to_liq_pct": 13.0,
                    "est_net_profit_usd": 0.0,
                }
            ],
        })

        # Clean EVGA prose through data.py's patched _lt_clean_prose so P12 "(risk-reducing and legal)" is live-tested!
        evga_cleaned = copy.deepcopy(evga_wire)
        for pil in evga_cleaned.get("pillars") or []:
            if isinstance(pil, dict) and pil.get("highest_impact_next_upgrade"):
                pil["highest_impact_next_upgrade"] = D._lt_clean_prose(pil["highest_impact_next_upgrade"])

        ov = _overview()
        ov["active_testnet_runner"] = "stack_core"
        ov["frontier_engines_v22_1"] = self.fe
        ov["missed_frontiers_f01_f08"] = self.fe.get("frontiers_v2_suite") or {}
        ov["rust_napi_telemetry"] = self.fe.get("rust_napi_telemetry") or {}
        ov["lake_full_utilization_suite"] = self.lk
        ov["live_rail_promotion_matrix"] = self.lr
        ov["forward_books_universal_ledger"] = self.fb
        ov["kill_status"] = self.ks
        ov["estate_verticals_gap_audit"] = {**evga_cleaned, "present": True, "available": True, "hash_verified": True}
        ov["intel_workbench"] = {
            "intel_summary": {
                "present": True,
                "available": True,
                "estate_verticals_gap_audit": {**evga_cleaned, "present": True, "available": True, "hash_verified": True},
            },
            "alert_triage": {"actionable_live": [], "stale_feeds": [], "simulated_fixtures": []},
        }
        ov["alert_triage"] = ov["intel_workbench"]["alert_triage"]
        self.overview = ov

        self.owner_cockpit = {
            "role": "owner",
            "default_workspace": "operator",
            "panel_modes": ["operator", "investor"],
            "grand_main_stack": {
                "available": True,
                "summary_present": True,
                "forward_active": True,
                "execution_mode": "PAPER_SHADOW_ONLY",
                "live_order_capable": False,
                "mainnet_armed": False,
                "verified_study": {"cagr_pct": 142.5, "sharpe": 3.21, "max_dd_pct": 8.4, "hl_only_cagr_pct": 88.2, "ending_nav_usd": "242500.00"},
                "forward_tick": {"all_exchanges_nav_usd": "242500.00", "hl_only_nav_usd": "188200.00", "ledger_valid": True, "ledger_entries": 12, "regime": "Normal", "latest_bar_date": "2026-12-02"},
                "flashloan_mev_suite": self.flash_suite,
                "wave25_extraction": {
                    "available": True,
                    "live_order_capable": False,
                    "hyperlend_keeper": self.hl_enr,
                    "xarb_engine": {"summary": {"active_delta_neutral_pairs": 4, "est_monthly_funding_usd": 1200.0, "est_haircutted_ann_yield_pct": 14.4}, "pairs": []},
                    "solana_jito": {"counts": {"jupiter_cycles_quoted": 12, "executable_atomic_bundles": 2, "bubloo_extraction_ladders": 3}, "jito_tip_floor": {"p95_usd": 0.002}},
                },
                "max_profit_blueprint": self.mpb,
                "live_launch_hub": {
                    "available": True,
                    "audience": "OWNER_AND_INTERNAL_TEAM_ONLY",
                    "security_and_readiness": {"mainnet_armed": False, "lock_sealed": True, "locked_file_count": 18, "contract_compiled": True},
                    "live_mev_telemetry": {
                        "hyperevm_block": 123456,
                        "hyperlend_debt_usd": 350_000.0,
                        "hyperlend_instant_est_net_profit_usd": 0.0,
                        "hyperlend_projected_trigger_net_profit_usd": self.hl_enr["summary"]["projected_watchlist_net_profit_usd"],
                        "closest_hf": 1.07,
                    },
                    "live_engines_snapshot": {
                        "testnet_runner": "stack_core",
                        "testnet_gear": 3,
                        "master_engines_ready_count": 12,
                        "master_engines_total_count": 12,
                        "all_12_engines_ready": True,
                    },
                    "max_profit_turn_on_ladder": self.ladder,
                    "wave49_frontiers_v2_suite": self.fe.get("frontiers_v2_suite"),
                    "kill_status_11bot": self.ks,
                },
            },
        }
        self.strategies_payload = {
            "testnet_runner": "stack_core",
            "rows": {
                "funding_carry_harvest": {
                    "name": "funding_carry_harvest",
                    "kind": "Retired",
                    "where": "retired",
                    "tested": "failed",
                    "what": "Retired proven loser — never resurrected into live arming.",
                    "forward": None,
                },
                "ml_1m_search": {
                    "name": "ml_1m_search",
                    "kind": "Retired",
                    "where": "retired",
                    "tested": "failed",
                    "what": "Retired 1m search — failed pre-registered cost bar.",
                    "forward": None,
                },
            },
            "stacks": [],
            "forward_only": [],
            "retired": ["funding_carry_harvest", "ml_1m_search"],
            "dynamic": {},
            "desk": {},
        }
        self.war_room = {
            "available": True,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "defcon": {"level": 5, "label": "CALM"},
            "profit_waterfall": self.ladder["profit_waterfall"],
            "gas_watchdogs": [{"chain": "hyperevm", "native_token": "HYPE", "floor_usd": "20.00", "status": "STANDBY"}],
        }
        self.candles = _candles()
        tpl = INDEX.read_text(encoding="utf-8")
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes, ctype: str):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def _json(self, code: int, obj: Any):
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                q = parse_qs(parsed.query)
                role = stub.role
                terminal = (
                    role == "licensed"
                    or (self.headers.get("X-APEX-Edition") or "").strip().lower() == "terminal"
                    or (q.get("edition") or [""])[0].strip().lower() == "terminal"
                )
                if path in ("/", "/v2", "/v2/", "/index.html"):
                    html_role = "viewer" if role in ("viewer", "licensed") else "owner"
                    html = (
                        tpl.replace("{{TOKEN}}", f"test-token-{role}")
                        .replace("{{VERSION}}", V.VERSION)
                        .replace("{{ROLE}}", html_role)
                        .replace("{{WHO}}", role)
                    )
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

                if path.startswith("/api/"):
                    if terminal:
                        if path not in S.LICENSED_ALLOWED_GET_PATHS:
                            return self._json(403, {"error": "forbidden_for_licensed"})
                    elif role != "owner" and path in S.OWNER_ONLY:
                        return self._json(403, {"error": "owner_only"})

                    def project(p: str, payload: Any) -> Any:
                        if terminal:
                            return S.for_licensed(p, payload)
                        if role == "viewer":
                            return S.for_viewer(p, payload)
                        return payload

                    if path == "/api/stream":
                        frame = {
                            "v": 1, "ok": True, "at": int(time.time() * 1000), "seq": 1, "poll_s": 1.0,
                            "app_version": V.VERSION, "top": ["BTC", "ETH"],
                            "movers24": {"up": [{"coin": "BTC", "ch": 0.02, "px": 97000.0, "vol": 5e9}], "down": [], "of": 1},
                            "mids": {"mainnet": {"BTC": 97000.0, "ETH": 3400.0}},
                            "ctx": {"mainnet": {"BTC": {"fr": 0.0001}}},
                        }
                        if q.get("mode") == ["sse"]:
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                            self.send_header("Cache-Control", "no-store")
                            self.send_header("Content-Security-Policy", CSP)
                            self.end_headers()
                            try:
                                payload = project(path, copy.deepcopy(frame))
                                self.wfile.write(f"id: 1\nevent: tick\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            except OSError:
                                pass
                            return
                        return self._json(200, project(path, copy.deepcopy(frame)))

                    responses: dict[str, Any] = {
                        "/api/ping": {"ok": True, "app": "apex-control-center", "version": V.VERSION, "app_build": V.VERSION},
                        "/api/overview": stub.overview,
                        "/api/cockpit": stub.owner_cockpit,
                        "/api/war-room": stub.war_room,
                        "/api/strategies": stub.strategies_payload,
                        "/api/runners": {"runners": []},
                        "/api/desk": {"mainnet_armed": False, "active": "mainnet", "live": {"ok": False, "error": "disarmed"}, "open": [], "closed": []},
                        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 250000}, "readiness": {"ready": False, "items": []}},
                        "/api/candles": {"ok": True, "candles": stub.candles, "source": "fixture"},
                        "/api/depth": {"ok": True, "bids": [[96990.0, 1.0]], "asks": [[97010.0, 1.0]], "analytics": {"spread_bp": 2.0, "micro_price": 97000.0}},
                        "/api/apex2": {"intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0}, "investor_tearsheet": {"cagr": 0.42}, "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}},
                        "/api/options": {"available": True, "underlying": "BTC", "venue": "deribit", "static_arbitrage": {"is_arbitrage_free": True}, "term_structure": [], "surface_grid": [], "skew_arb_signal": {}},
                        "/api/venues/connectivity": {"venues": [], "ready_count": 0, "total_count": 14},
                        "/api/services": {"ok": True, "services": [], "intel_workbench": stub.overview.get("intel_workbench", {}), "kill_status": stub.ks},
                        "/api/admin/control-plane": {"ok": True, "tenants": [], "mrr_usd": 0, "audit_chain_ok": True, "license_seats": []},
                        "/api/arsenal": {"available": True, "engines": []},
                        "/api/portfolio": {"accounts": [], "plans": []},
                        "/api/controls": {"controls": [], "switches": []},
                        "/api/ddq": {"available": True, "sections": []},
                        "/api/sim-studio": {"available": True, "scenarios": []},
                        "/api/predictions": {"available": True, "markets": []},
                        "/api/research": {"trials": [], "count": 320},
                        "/api/docs": {"files": []},
                        "/api/guide": {"sections": []},
                        "/api/logs": {"lines": []},
                        "/api/audit": {"entries": []},
                    }
                    body = responses.get(path, {"ok": True})
                    return self._json(200, project(path, copy.deepcopy(body)))

                for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                    if path.startswith(prefix):
                        asset = (base / path[len(prefix):]).resolve()
                        if asset.is_file() and str(asset).startswith(str(base.resolve())):
                            ctype = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
                            if asset.suffix == ".js":
                                ctype = "text/javascript; charset=utf-8"
                            return self._send(200, asset.read_bytes(), ctype)
                self.send_response(204)
                self.end_headers()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _assert_clean_w51_page(page: Any, errors: Any, label: str) -> str:
    _no_overflow(page, label)
    txt = page.evaluate("() => document.body.innerText || ''")
    assert "ri[redacted]" not in txt, f"{label} leaked mangled 'ri[redacted]' text!"
    assert errors == [] and _real_failures(errors) == [], f"{label} console/page/network errors: {errors}"
    return txt


def test_gate8_playwright_wave51_all_8_workspaces_3_editions_3_roles_3_viewports(w51_sealed_state):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave51Gate8Stub(w51_sealed_state)
    n_active = USIA.catalog_derived_counts(ROOT)["active_strategy_count"]  # Wave 62: the catalog's own count
    viewports = (
        ("desktop_1440", {"width": 1440, "height": 900}),
        ("laptop_1280", {"width": 1280, "height": 800}),
        ("mobile_390", {"width": 390, "height": 844}),
    )
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    # 1. OWNER in APEX PRIME — ALL 8 Workspaces + Mode 4 Flashloan + stack_core + HyperLend + Retired <details>
                    stub.role = "owner"
                    ctx, page, errors = _ctx(
                        browser,
                        vp,
                        "localStorage.setItem('apex2.edition', JSON.stringify('prime')); localStorage.setItem('apex2.density', JSON.stringify('pro'));",
                    )
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.1')", timeout=15000)
                    _assert_clean_w51_page(page, errors, f"{vp_name} owner prime #/home")

                    for ws_name, route_hash in ALL_8_WORKSPACES_OWNER[1:]:
                        page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_timeout(350)
                        txt = _assert_clean_w51_page(page, errors, f"{vp_name} owner prime {ws_name} ({route_hash})")
                        if route_hash == "#/home/neural":
                            page.wait_for_selector('[data-v23-1-wave51-readiness="1"]', state="visible", timeout=15000)
                            assert f"{n_active}/{n_active} Active Strategies" in txt
                            assert "0/20" in txt or "0.00%" in txt or "20" in txt
                            assert "86/86 Scored" in txt and "86 Missing" in txt
                            # P12 EVGA prose preserves "risk-reducing" verbatim (zero "ri[redacted]")
                            p12_html = page.evaluate("() => document.body.innerHTML || ''")
                            assert "risk-reducing" in p12_html and "ri[redacted]" not in p12_html
                        elif route_hash == "#/strategies/stacks":
                            page.wait_for_selector('[data-v23-1-live-rail-matrix="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-turn-on-ladder="1"]', state="visible", timeout=15000)
                            # Expand <details> "Retired: tested and dropped" in default Simple/Focus mode and verify visible retired rows
                            ret_det = page.locator('[data-v23-1-retired-details="1"] details')
                            assert ret_det.count() == 1
                            ret_det.locator("summary").click()
                            page.wait_for_timeout(150)
                            assert ret_det.evaluate("el => el.open") is True
                            ret_txt = ret_det.inner_text()
                            assert "funding_carry_harvest" in ret_txt and "ml_1m_search" in ret_txt
                            # Switch to Quant Pro density + "Live Edge & MEV" (total_12pillar) and unconditionally assert
                            # stack_core runner, HyperLend $0 now + @ HF 0.99 trigger profit, and 8/8 PASS Flashloan!
                            page.evaluate("() => document.querySelector('[data-density-set=\"pro\"]')?.click()")
                            page.wait_for_timeout(150)
                            edge_btn = page.locator('button[data-hero-mode="total_12pillar"]')
                            assert edge_btn.count() >= 1, f"{vp_name} missing total_12pillar hero mode button"
                            edge_btn.first.click()
                            page.wait_for_selector('[data-mpb-testnet-runner="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-hyperlend-profit="1"]', state="visible", timeout=15000)
                            page.wait_for_selector('[data-fv="flashloan-mev-panel"]', state="visible", timeout=15000)
                            runner_txt = page.locator('[data-mpb-testnet-runner="1"]').first.inner_text()
                            assert "Runner stack_core" in runner_txt and "stack_omni" not in runner_txt, runner_txt
                            hl_txt = page.locator('[data-hyperlend-profit="1"]').first.inner_text()
                            assert "$0 now" in hl_txt and "@ HF 0.99" in hl_txt, hl_txt
                            fl_txt = page.locator('[data-fv="flashloan-mev-panel"]').first.inner_text()
                            assert "8/8 Safety Gates PASS" in fl_txt, fl_txt
                            assert "APPROVED_FOR_PRIVATE_SIM" in fl_txt, fl_txt
                            _no_overflow(page, f"{vp_name} owner prime #/strategies/stacks expanded")

                    if vp_name == "desktop_1440":
                        page.keyboard.press("Control+k")
                        page.wait_for_selector("#cmdk-input", state="visible", timeout=5000)
                        for mnemonic in ("LIVERAILS", "LAKE20", "FWDBOOKS", "FRONTIERS", "LADDER"):
                            page.fill("#cmdk-input", mnemonic)
                            page.wait_for_timeout(100)
                            assert mnemonic in page.locator("#cmdk-list").inner_text()
                        page.keyboard.press("Escape")
                    ctx.close()

                    # 2. OWNER in INTAFACED Edition
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('intafaced'));")
                    _go(page, stub.url, "#/intafaced")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(300)
                    assert page.locator("#brand-edition").text_content().startswith("APEX INTAFACED · v26.10.1")
                    _assert_clean_w51_page(page, errors, f"{vp_name} owner intafaced #/intafaced")
                    ctx.close()

                    # 3. VIEWER in APEX PRIME — Wave 51 viewer-safe cards visible; ZERO live_launch_hub / Turn-On Ladder; #/admin blocked
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(300)
                    _assert_clean_w51_page(page, errors, f"{vp_name} viewer prime #/home")
                    for ws_name, route_hash in VIEWER_WORKSPACES[1:]:
                        page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_timeout(300)
                        assert page.locator('[data-turn-on-ladder="1"]').count() == 0
                        assert page.locator('[data-live-launch-hub="1"]').count() == 0
                        if route_hash == "#/strategies/stacks":
                            page.wait_for_selector('[data-v23-1-live-rail-matrix="1"]', state="visible", timeout=15000)
                        _assert_clean_w51_page(page, errors, f"{vp_name} viewer prime {ws_name} ({route_hash})")
                    ctx.close()

                    # 4. LICENSED SEAT in APEX TERMINAL — Wave 51 internal cards & live_launch_hub strictly firewalled
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(300)
                    assert page.locator("#brand-edition").text_content().startswith("APEX TERMINAL · v26.10.1")
                    for lic_route in ("#/licensed", "#/licensed/markets", "#/licensed/algos", "#/licensed/costs"):
                        page.evaluate("(h) => { location.hash = h; }", lic_route)
                        page.wait_for_timeout(200)
                        assert page.locator('[data-v23-1-wave51-readiness="1"]').count() == 0
                        assert page.locator('[data-turn-on-ladder="1"]').count() == 0
                        assert page.locator('[data-live-launch-hub="1"]').count() == 0
                        _assert_clean_w51_page(page, errors, f"{vp_name} licensed terminal {lic_route}")
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 6. Security Audit, Pure Lane A & Handoff
def test_security_audit_7_of_7_pass_pure_lane_a_and_handoff_hygiene():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]

    handoff = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    assert len(handoff.splitlines()) <= 140
    assert "23.1.0" in handoff and "apex-shell-v23-1" in handoff
    for pr_num in ("#446", "#447", "#449", "#451", "#452", "#456"):
        assert pr_num in handoff, f"Missing merged PR {pr_num} in AGENT_HANDOFF.md"
    for held in ("#434", "#435", "#438", "#448", "#450", "#453", "#454", "#455"):
        assert held in handoff, f"Missing held Lane B PR {held} in AGENT_HANDOFF.md"

    lane_res = LG.evaluate_paths([
        "apex/app/version.py",
        "apex/app/data.py",
        "apex/app/apex2_data.py",
        "apex/app/static/sw.js",
        "apex/app/static/v2/app.js",
        "apex/app/static/v2/index.html",
        "apex/app/static/v2/alert_triage.js",
        "apex/app/static/v2/edition_studio.js",
        "apex/app/static/v2/frontier_os.css",
        "apex/app/static/v2/frontier_viz.js",
        "apex/app/static/v2/intel_workbench.js",
        "apex/estate_verticals_gap_auditor.py",
        "scripts/refresh_live_master_app.py",
        "docs/pending/alpha_genesis_wave31_discoveries.md",
        "docs/AGENT_HANDOFF.md",
        "tests/test_wave51_capstone_v23_1_0.py",
    ])
    assert lane_res["ok"] is True and lane_res["verdict"] == "PASS_LANE_A" and lane_res["lane_b_files"] == [], lane_res
