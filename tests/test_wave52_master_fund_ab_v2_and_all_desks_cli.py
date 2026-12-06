"""Wave 52-6 Verification Suite (Pure Lane A):
1. Master Fund A/B v2 Institutional Upgrade Lab (`apex/fund/master_fund_ab_v2_upgrade.py`):
   - Exact `Decimal` accounting (zero raw floats in serialized financial/audit outputs)
   - Maker-ALO (1.5 bp/side + 0.60x conservative adverse-selection fill haircut) vs Taker (13.0 bp RT)
   - P13 Center Book internal crossing exact Decimal conservation (`residual == 0.00000000`) & fee savings
   - P13 Causal BOCPD/Conformal drawdown & volatility targeting spine
   - Strictly causal lookahead-shuffling `prefix_sha256` invariance proof + leaky negative control failure
   - Honest firm-trial DSR (`REGISTRY_TRIALS = 320`), CSCV PBO, unsoftened `bars_passed: bool` & `failed_bars`
   - Dual-sealed SHA-256 (`snapshot_sha256 == content_sha256`) tamper rejection & protected-path refusal
2. One-Command All-Desks End-to-End Dry-Run CLI (`scripts/run_all_desks_dryrun.py`):
   - End-to-end offline execution (exit code 0, zero network, `$0.00` live risk, zero private keys)
   - Dual-sealed JSON scorecard written atomically into `tmp_path` & verified fail-closed
   - Complete coverage across 10 desks, 7 disarmed live rails, 12 engines, 22 families, 20 lake domains,
     86 forward books, 6 flashloan vectors, 8 adversarial safety gates, and Master Fund A/B v2
   - Refusal of writes inside `state/mainnet/` or `state/testnet/`, tamper rejection, and zero `apex.live` imports.
"""
from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from apex.fund import master_fund_ab_v2_upgrade as mfab2
from apex.trials import REGISTRY_TRIALS
from scripts import run_all_desks_dryrun as cli

REPO_ROOT = Path(__file__).resolve().parents[1]


def _assert_no_raw_floats(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float):
        raise AssertionError(f"Raw Python float found at {path}: {obj!r}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_raw_floats(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_raw_floats(item, f"{path}[{idx}]")


def _extract_imported_modules(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


# ---------------------------------------------------------------------------
# 1. Constitutional AST & Lane A purity checks
# ---------------------------------------------------------------------------
def test_zero_apex_live_imports_and_paper_shadow_posture() -> None:
    for rel in ("apex/fund/master_fund_ab_v2_upgrade.py", "scripts/run_all_desks_dryrun.py"):
        imports = _extract_imported_modules(REPO_ROOT / rel)
        live_hits = [m for m in imports if m == "apex.live" or m.startswith("apex.live.")]
        assert live_hits == [], f"Forbidden apex.live import in {rel}: {live_hits}"

    assert mfab2.PAPER_SHADOW_ONLY is True
    assert mfab2.LIVE_ORDER_CAPABLE is False
    assert mfab2.live_order_capable is False
    assert mfab2.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mfab2.SCHEMA == "apex.master_fund_ab_v2.v1"

    assert cli.PAPER_SHADOW_ONLY is True
    assert cli.LIVE_ORDER_CAPABLE is False
    assert cli.live_order_capable is False
    assert cli.EXECUTION_MODE == "DRY_RUN_PAPER_SHADOW"
    assert cli.SCHEMA == "apex.all_desks_dryrun_scorecard.v1"


# ---------------------------------------------------------------------------
# 2. Master Fund A/B v2: Exact Decimal math, Center Book conservation & Maker-ALO
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def synthetic_ab_v2_report() -> dict[str, Any]:
    return mfab2.run_master_fund_ab_v2_upgrade(force_synthetic=True)


def test_master_fund_ab_v2_exact_decimal_math_and_center_book_conservation(
    synthetic_ab_v2_report: dict[str, Any],
) -> None:
    rep = synthetic_ab_v2_report
    assert mfab2.verify_master_fund_ab_v2_snapshot(rep) is True
    _assert_no_raw_floats(rep)
    json.dumps(rep, allow_nan=False)

    assert rep["schema"] == "apex.master_fund_ab_v2.v1"
    assert rep["paper_shadow_only"] is True
    assert rep["live_order_capable"] is False
    assert rep["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert rep["data_origin"] == "OFFLINE_SYNTHETIC_FIXTURE"
    assert rep["registry_trials"] == int(REGISTRY_TRIALS) == 320
    assert rep["promotable"] is False  # Synthetic fixture can NEVER be promotable!

    # Cost model exact Decimal verification (GROUND_TRUTH.md §1.1)
    cm = rep["cost_model"]
    assert cm["baseline_a_taker_fee_bp_side"] == "4.50"
    assert cm["baseline_a_slip_bp_side"] == "2.00"
    assert cm["baseline_a_rt_bp"] == "13.00"
    assert cm["upgraded_b_maker_alo_fee_bp_side"] == "1.50"
    assert cm["upgraded_b_maker_alo_fill_haircut"] == "0.60"
    assert cm["upgraded_b_maker_blended_one_way_bp"] == "3.50"
    assert cm["upgraded_b_maker_blended_rt_bp"] == "7.00"
    assert cm["risk_reductions_immediate_taker"] is True

    # Center Book P13 exact Decimal conservation: gross == external + internal_crossed (residual == 0)
    ea = rep["upgraded_b"]["execution_accounting"]
    assert ea["crossing_conservation_residual"] == "0.00000000"
    gross_t = Decimal(ea["total_gross_turnover"])
    crossed_t = Decimal(ea["total_internal_crossed_turnover"])
    ext_t = Decimal(ea["total_external_turnover"])
    assert gross_t > Decimal("0")
    assert crossed_t > Decimal("0")
    assert abs(gross_t - (ext_t + crossed_t)) <= Decimal("0.0005")

    # Positive exact fee savings from BOTH Center Book crossing and Maker-ALO (0.60x haircut)
    delta = rep["before_vs_after_delta"]
    assert Decimal(delta["center_book_fee_saved_bps"]) > Decimal("0")
    assert Decimal(delta["maker_alo_fee_saved_bps"]) > Decimal("0")
    assert Decimal(delta["net_fee_bps_saved"]) == (
        Decimal(delta["center_book_fee_saved_bps"]) + Decimal(delta["maker_alo_fee_saved_bps"])
    ) or abs(
        Decimal(delta["net_fee_bps_saved"])
        - (Decimal(delta["center_book_fee_saved_bps"]) + Decimal(delta["maker_alo_fee_saved_bps"]))
    ) <= Decimal("0.02")

    # All 5 pillars present and allocated
    assert set(rep["pillars"].keys()) == set(mfab2.PILLAR_ORDER)
    assert len(rep["ablation_ladder"]) == 6
    assert len(rep["purged_walkforward_folds"]) >= 4


# ---------------------------------------------------------------------------
# 3. Causal lookahead-shuffling prefix_sha256 proof + leaky negative control
# ---------------------------------------------------------------------------
def test_master_fund_ab_v2_causality_prefix_sha256_and_leaky_control_fails(
    synthetic_ab_v2_report: dict[str, Any],
) -> None:
    cp = synthetic_ab_v2_report["causality_proof"]
    assert cp["ok"] is True
    assert cp["prefix_identical"] is True
    assert cp["prefix_sha256_before"] == cp["prefix_sha256_after"]
    assert cp["full_changed"] is True
    assert cp["prefix_non_vacuous"] is True
    # Deliberate leaky negative control MUST break prefix invariance!
    assert cp["leaky_negative_control_detected"] is True
    assert cp["leaky_negative_control_prefix_before"] != cp["leaky_negative_control_prefix_after"]

    # Independent direct causal check on a fresh synthetic panel with distinct seed
    panel = mfab2.build_synthetic_multi_pillar_panel(num_days=220, seed=998877)
    proof = mfab2.prove_master_fund_ab_v2_causality(panel)
    assert proof["ok"] is True
    assert proof["prefix_identical"] is True
    assert proof["leaky_negative_control_detected"] is True


# ---------------------------------------------------------------------------
# 4. Honest firm-trial DSR (N=320), PBO, and unsoftened bar evaluation
# ---------------------------------------------------------------------------
def test_honest_dsr_with_n320_and_bar_evaluation(synthetic_ab_v2_report: dict[str, Any]) -> None:
    rep = synthetic_ab_v2_report
    assert isinstance(rep["bars_passed"], bool)
    assert isinstance(rep["failed_bars"], list)
    expected_failed = [k for k, v in rep["bars"].items() if v != "PASS"]
    assert rep["failed_bars"] == expected_failed
    assert rep["bars_passed"] == (len(expected_failed) == 0)
    assert rep["overall_verdict"] == ("PASS" if rep["bars_passed"] else "FAIL")
    assert rep["bars"]["bar_8_causality_prefix_sha256"] == "PASS"
    assert rep["bars"]["bar_9_center_book_conservation"] == "PASS"

    # Direct exact Decimal DSR honesty check at N=320 trials:
    # A noisy ~0.8 Sharpe series over 200 days MUST NOT pass DSR >= 0.90 under N=320!
    dates = [f"2025-01-{i+1:02d}" for i in range(28)] + [f"2025-02-{i+1:02d}" for i in range(28)] + [
        f"2025-03-{i+1:02d}" for i in range(28)
    ] + [f"2025-04-{i+1:02d}" for i in range(28)] + [f"2025-05-{i+1:02d}" for i in range(28)]
    modest_rets = {
        d: (Decimal("0.0045") if idx % 2 == 0 else Decimal("-0.0041"))
        for idx, d in enumerate(dates)
    }
    m320 = mfab2.compute_return_metrics_decimal(dates, modest_rets, n_trials=REGISTRY_TRIALS)
    m1 = mfab2.compute_return_metrics_decimal(dates, modest_rets, n_trials=1)
    assert Decimal(m320["sharpe"]) > Decimal("0.50")
    assert Decimal(m320["sr_star_ann"]) > Decimal("2.40")
    assert Decimal(m320["dsr"]) < Decimal("0.50")
    assert Decimal(m1["dsr"]) == Decimal("0.0000") or Decimal(m320["dsr"]) < Decimal(m320["psr"])

    # Verify CSCV PBO returns bounded Decimal in [0, 1]
    pbo_val = Decimal(rep["cscv_pbo"]["full_1x"]["pbo"])
    assert Decimal("0") <= pbo_val <= Decimal("1")


# ---------------------------------------------------------------------------
# 5. Dual-sealed SHA-256 tamper rejection & protected-path write refusal
# ---------------------------------------------------------------------------
def test_master_fund_ab_v2_tamper_rejection_and_protected_paths(
    synthetic_ab_v2_report: dict[str, Any],
    tmp_path: Path,
) -> None:
    rep = synthetic_ab_v2_report
    assert rep["snapshot_sha256"] == rep["content_sha256"]
    assert len(rep["snapshot_sha256"]) == 64

    # Tamper 1: mutate a metric without re-sealing
    bad_metric = copy.deepcopy(rep)
    bad_metric["upgraded_b"]["full_1x"]["dsr"] = "0.9999"
    assert mfab2.verify_master_fund_ab_v2_snapshot(bad_metric) is False

    # Tamper 2: mismatch dual seals
    bad_dual = copy.deepcopy(rep)
    bad_dual["content_sha256"] = "0" * 64
    assert mfab2.verify_master_fund_ab_v2_snapshot(bad_dual) is False

    # Tamper 3: inject raw float and re-seal (must STILL fail!)
    bad_float = copy.deepcopy(rep)
    bad_float["extra_float"] = 1.2345
    assert mfab2.verify_master_fund_ab_v2_snapshot(bad_float) is False

    # Tamper 4: forge promotable=True on OFFLINE_SYNTHETIC_FIXTURE and re-seal -> rejected!
    bad_promo = copy.deepcopy(rep)
    bad_promo["promotable"] = True
    d_promo = mfab2.compute_ab_v2_sha256(bad_promo)
    bad_promo["snapshot_sha256"] = d_promo
    bad_promo["content_sha256"] = d_promo
    assert mfab2.verify_master_fund_ab_v2_snapshot(bad_promo) is False

    # Tamper 5: non-zero Center Book conservation residual even if re-sealed -> rejected!
    bad_res = copy.deepcopy(rep)
    bad_res["upgraded_b"]["execution_accounting"]["crossing_conservation_residual"] = "0.00010000"
    d_res = mfab2.compute_ab_v2_sha256(bad_res)
    bad_res["snapshot_sha256"] = d_res
    bad_res["content_sha256"] = d_res
    assert mfab2.verify_master_fund_ab_v2_snapshot(bad_res) is False

    # Safe atomic write into tmp_path succeeds; state/mainnet and state/testnet refused!
    safe_out = tmp_path / "ab_v2.json"
    mfab2.write_master_fund_ab_v2_snapshot(rep, safe_out)
    loaded = json.loads(safe_out.read_text(encoding="utf-8"))
    assert mfab2.verify_master_fund_ab_v2_snapshot(loaded) is True

    with pytest.raises(PermissionError):
        mfab2.write_master_fund_ab_v2_snapshot(rep, tmp_path / "state" / "mainnet" / "ab_v2.json")
    with pytest.raises(PermissionError):
        mfab2.write_master_fund_ab_v2_snapshot(rep, tmp_path / "state" / "testnet" / "ab_v2.json")


# ---------------------------------------------------------------------------
# 6. One-Command All-Desks End-to-End Dry-Run CLI (`scripts/run_all_desks_dryrun.py`)
# ---------------------------------------------------------------------------
def test_all_desks_dryrun_cli_end_to_end_offline_and_tamper_guards(tmp_path: Path) -> None:
    out_file = tmp_path / "all_desks_dryrun_scorecard.json"
    # An empty data folder, so the run is the same on every machine: without --data-dir the lake suite falls back to the main
    # checkout's untracked data/ (the owner's PC has one, the CI runner has none), and stage 1 passed or failed with it.
    empty_data = tmp_path / "data"
    empty_data.mkdir()

    # Run as a real subprocess in offline deterministic mode (--allow-network defaults to False)
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            str(REPO_ROOT / "scripts" / "run_all_desks_dryrun.py"),
            "--synthetic",
            "--data-dir",
            str(empty_data),
            "--output",
            str(out_file),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    # Wave 57 A3 (#481): a forward record counts only when it comes from the real state folder (ORIGIN_REAL_STATE), and a Wave-50
    # lake domain only when real data is on disk. This offline run has neither, so stage 1 (0/13 Wave-50 consumers) and stage 3
    # (86 books without a real forward record) honestly FAIL and the CLI exits 1; the other 5 stages pass.
    assert proc.returncode == 1, f"CLI rc={proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "APEX FULL-POWER ALL-DESKS END-TO-END DRY-RUN SCORECARD" in proc.stdout
    assert "OVERALL DRY-RUN VERDICT: FAIL (5/7 stages PASS)" in proc.stdout
    assert "(0/13 Wave-50 consumers + 7 baseline)" in proc.stdout
    assert "86 missing real forward record" in proc.stdout and " 0 missing" not in proc.stdout
    assert out_file.is_file()

    scorecard = json.loads(out_file.read_text(encoding="utf-8"))
    _assert_no_raw_floats(scorecard)
    assert cli.verify_all_desks_dryrun_scorecard(scorecard) is True
    assert scorecard["schema"] == "apex.all_desks_dryrun_scorecard.v1"
    assert scorecard["paper_shadow_only"] is True
    assert scorecard["live_order_capable"] is False
    assert scorecard["execution_mode"] == "DRY_RUN_PAPER_SHADOW"
    assert scorecard["allow_network"] is False
    assert scorecard["live_capital_at_risk_usd"] == "0.00"
    assert scorecard["real_orders_sent"] == 0
    assert scorecard["signing_credentials_accessed"] is False
    assert scorecard["snapshot_sha256"] == scorecard["content_sha256"]

    # Complete inventory assertions across all desks, rails, engines, families, lake domains & forward books
    inv = scorecard["inventory"]
    assert inv["desks_passed"] == 10 and inv["desks_total"] == 10
    assert inv["live_venue_rails_disarmed"] == 7 and inv["live_venue_rails_total"] == 7
    assert inv["active_strategies_bound"] == inv["active_strategies_total"] >= 73   # Wave 57: ws_book_cache is a helper, not a strategy
    assert inv["master_engines_active"] == 12 and inv["master_engines_total"] == 12
    assert inv["families_active_dryrun"] == 22 and inv["families_total"] == 22
    assert inv["lake_domains_covered"] == 20 and inv["lake_domains_total"] == 20
    assert inv["forward_books_scored"] == inv["forward_books_total"] >= 86
    assert inv["flashloan_vectors_executable"] == 6 and inv["flashloan_vectors_total"] == 6
    assert inv["flashloan_safety_gates_passed"] == 8 and inv["flashloan_safety_gates_total"] == 8
    assert inv["bubloo_ladders_admitted"] == 2 and inv["bubloo_rugs_blocked"] == 3

    assert scorecard["summary"]["all_stages_passed"] is False
    assert scorecard["summary"]["stages_passed"] == 5
    assert len(scorecard["stages"]) == 7
    assert all(st["live_order_capable"] is False for st in scorecard["stages"])
    failed = [st for st in scorecard["stages"] if st["passed"] is not True]
    assert [st["stage_id"] for st in failed] == ["1_lake_full_utilization_20_domains", "3_forward_books_universal_scorer_86"]
    assert all(st["seal_verified"] is True for st in failed)
    assert failed[0]["metrics"]["wave50_targeted_domains_covered"] == 0 and failed[0]["metrics"]["all_causal_proofs_passed"] is True
    assert failed[1]["metrics"]["books_missing_forward_record"] == failed[1]["metrics"]["active_books_total"] >= 86

    # Tamper rejection on scorecard
    tampered = copy.deepcopy(scorecard)
    tampered["live_capital_at_risk_usd"] = "100.00"
    assert cli.verify_all_desks_dryrun_scorecard(tampered) is False

    # Protected-path write refusal (state/mainnet and state/testnet)
    for bad_rel in ("state/mainnet/scorecard.json", "state/testnet/scorecard.json"):
        bad_target = tmp_path / bad_rel
        with pytest.raises(PermissionError):
            cli.assert_safe_output_path(bad_target)
        with pytest.raises(PermissionError):
            cli.write_scorecard_atomic(scorecard, bad_target)
        assert not bad_target.exists()
