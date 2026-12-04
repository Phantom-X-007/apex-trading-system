"""Wave 46-B (Pure Lane A): Strategy tab, Arsenal and Frontier completeness, honestly.

Proves, without inventing a single Sharpe or P&L:
  1. ``apex/strategy_performance_ledger.py`` reads the resurrection lab with its own field names and verdicts,
     classifies retired companions and un-rescored archives, re-verifies sealed Wave 26-46 engine snapshots
     byte-exactly (tampered, unsealed or live-posture snapshots are refused), maps them as OWN or FAMILY
     evidence, adds the live-marked edge book's per-family paper tape and live scanner telemetry, and keeps
     every honesty, sealing, viewer-safety and read-only invariant of Wave 34-C (offline fixtures, CI, and the
     real local ``state/`` when one is available).
  2. ``apex/fund/benchmark_certifier.py`` emits no ``missing``-named field, audits that all 10 pillars are
     scored, and leaves every threshold, status and grade unchanged.
  3. ``arsenal_viz.js`` and ``frontier_viz.js`` in a Node VM: the Active & Launch-Ready / All Engines scope,
     honest pillar statuses (never a silent "OK"), the Tomorrow Go-Live & Zero-Collateral launch card with
     evidence-gated badges (AUTO-BLOCKED BLEEDER on LIQUIDATION_REBOUND), the APEX TERMINAL / viewer /
     non-owner firewall, esc() on hostile text, zero inline handlers and zero console errors.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pytest

from apex import strategy_performance_ledger as L
from apex.fund import benchmark_certifier as B
from apex.universal_strategy_infra_adapter import find_viewer_safety_violations
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
ARSENAL_JS = V2 / "arsenal_viz.js"
FRONTIER_JS = V2 / "frontier_viz.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

D = Decimal
NOW_MS = 1_796_100_000_000
NOW_DT = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=NOW_MS)
OWNED_FILES = (
    "apex/strategy_performance_ledger.py",
    "apex/fund/benchmark_certifier.py",
    "apex/app/static/v2/arsenal_viz.js",
    "apex/app/static/v2/frontier_viz.js",
    "tests/test_wave46b_strategy_tab_completeness_and_certifier.py",
)
SHARPE_KEYS = ("baseline_sharpe", "upgraded_sharpe", "sharpe_delta", "oos_sharpe", "dsr", "pbo")
METRIC_KEYS = SHARPE_KEYS + ("ann_return_pct", "max_dd_pct", "win_rate_pct", "profit_factor", "trade_count")
# apex/app/data.py (Lane A, not edited here) whitelists these provenance tags for the Strategy tab
APP_PROVENANCE_WHITELIST = frozenset({
    "REAL_PARQUET_WALKFORWARD", "MASTER_FUND_AB_VERIFIED", "LIVE_PAPER_TAPE", "RETIRED_RESURRECTION_AB", "SUBSYSTEM_MEASURED",
    "PERSISTED_ENGINE_RUN_REAL_DATA", "CI_DETERMINISTIC_BENCHMARK", "INFRA_OR_SUPPORT_MODULE", "NOT_YET_BACKTESTED",
})
NO_SHARPE_VERDICTS = frozenset({
    L.VERDICT_AWAITING, L.VERDICT_ARCHIVED, L.VERDICT_MODEL, L.VERDICT_SCANNER, L.VERDICT_ARCHIVED_RUN, L.VERDICT_UNINIT,
    L.VERDICT_BLEEDER, L.VERDICT_NOT_YET, L.VERDICT_NO_PNL,
})


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj, indent=2), encoding="utf-8")


def _seal(body: Mapping[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in body.items() if k != "snapshot_sha256"}
    out["snapshot_sha256"] = hashlib.sha256(
        json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    return out


def _posture(**kw: Any) -> Dict[str, Any]:
    return {"paper_shadow_only": True, "live_order_capable": False, **kw}


def _fingerprint(root: Path) -> Dict[str, Tuple[int, str]]:
    out: Dict[str, Tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (0, "DIR") if p.is_dir() else (len(p.read_bytes()), hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def _walk(obj: Any):
    yield obj
    if isinstance(obj, Mapping):
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _walk(v)


def _lab_entry(sid: str, before: Tuple[str, str], after: Tuple[str, str], verdict: str = "STILL_FAILED_CONFIRMED") -> Dict[str, Any]:
    return {
        "strategy_id": sid, "verdict": verdict, "data_origin": "LOCAL_REAL_PARQUET", "causal_proof_ok": True,
        "evaluation_role": "CORE_ENGINE", "linked_core_engine": None,
        "before": {"sharpe_full": before[0], "sharpe_oos": before[1], "max_dd_pct": "20.9548", "trade_count": 29299},
        "after": {"sharpe_full": after[0], "sharpe_oos": after[1], "max_dd_pct": "17.9163", "ann_return_pct": "-2.6324",
                  "profit_factor": "0.9635", "win_rate_pct": "48.7294", "trade_count": 11742},
        "dsr": {"after": {"dsr": "0.000027"}, "before": {"dsr": "0.001310"}},
        "pbo": {"pbo": "0.2341", "n_configs": 6},
    }


@pytest.fixture(scope="module")
def w46_state(tmp_path_factory: pytest.TempPathFactory) -> Path:
    state = tmp_path_factory.mktemp("w46b_state") / "state"
    fresh = _iso(NOW_DT - timedelta(minutes=5))
    # --- resurrection lab in its real on-disk format (sharpe_full / sharpe_oos, entry-level dsr / pbo, verdicts)
    _write(state / "retired_resurrection_lab.json", {
        "schema": "apex.retired_resurrection_lab.v1",
        "results": [
            _lab_entry("strategies.funding_persistence", ("0.4285", "-0.6125"), ("-0.2546", "-1.7907")),
            _lab_entry("gold_sar.engine", ("-44.6360", "-40.0000"), ("-14.3263", "-11.4979")),
            {"strategy_id": "gold_sar.study", "verdict": "COMPANION_HARNESS_LINKED", "evaluation_role": "STUDY_HARNESS",
             "linked_core_engine": "gold_sar.engine", "after": None, "before": None},
            {"strategy_id": "not.a.registry.module", "verdict": "STILL_FAILED_CONFIRMED", "after": {"sharpe_full": "1"}},
        ],
    })
    # --- sealed Wave 26-46 engine snapshots
    _write(state / "missed_frontiers_f01_f08.json", _seal(_posture(
        schema="apex.missed_frontiers_f01_f08.v1",
        summary={"frontiers_built": 2, "honest_headline": "1 of 2 frontiers backtested on real data; 0 cleared a bar."},
        frontiers=[
            {"frontier_id": "F07", "title": "Wing-hedged VRP options engine", "built": True, "causal_proof_passed": True,
             "evidence_class": "REAL_DATA_BACKTEST", "real_data_backtested": True, "real_data_premise_tested": False,
             "verdict": {"edge_status": "FAILS_PRE_REGISTERED_BAR", "oos_net_sharpe": "-1.6935", "oos_t_stat": "-1.2"}},
            {"frontier_id": "F08", "title": "Bridge and intent-solver fill economics", "built": True, "causal_proof_passed": True,
             "evidence_class": "MODEL_ONLY_PARAMETERS_ASSUMED", "real_data_backtested": False, "real_data_premise_tested": False,
             "verdict": {"edge_status": "MODEL_ONLY_NO_EDGE_CLAIMED", "oos_net_sharpe": None}},
        ])))
    _write(state / "hl_kalman_statarb.json", _seal(_posture(
        schema="apex.hl_tradable_kalman_statarb.v1",
        summary={"real_data_backtested": True, "edge_status": "FAILS_PRE_REGISTERED_BAR", "pairs_accepted": 11, "total_trades": 22,
                 "causal_proof_passed": True},
        verdict={"edge_status": "FAILS_PRE_REGISTERED_BAR"},
        study={"basket": {"full_dev": {"sharpe": "-1.5686", "max_drawdown_pct": "16.150"}, "out_of_sample": {"sharpe": "-1.6191"}}})))
    _write(state / "meme_m7_m10_expansion.json", _seal(_posture(
        schema="apex.meme_m7_m10_expansion.v1",
        summary={"modules_built": 4, "causal_proofs_passed": 4, "real_data_backtested_count": 0, "pending_live_feeds_count": 6})))
    _write(state / "liq_oracle_desk.json", _seal(_posture(
        schema="apex.liq_desk.cascade_and_radar.v1", o2_front_run_magnet={"active": True}, prohibits_price_pushing=True,
        coupling_11_weekend_fade_veto={"veto": True}, o4_vetoed_tokens=[], kernel_gas=1e-05)))
    _write(state / "atomic_flash_loan_engine.json", _seal(_posture(
        schema="apex.atomic_flash_loan_engine.v1",
        summary={"decision_count": 30, "internal_errors": 0,
                 "by_verdict": {"EXECUTE_SHADOW": 19, "REFUSED": 8, "REVERT_NO_TRADE": 1, "NO_ACTION": 2},
                 "by_pattern": {"FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ": {"EXECUTE_SHADOW": 7, "NO_ACTION": 1}},
                 "by_chain_family": {"SOLANA": {"EXECUTE_SHADOW": 3, "REFUSED": 3}}})))
    _write(state / "detective_file_h1_h16.json", _seal(_posture(
        schema="apex.detective_file_h1_h16.v1", summary={"holes_total": 16, "real_data_backtested_count": 0},
        holes={"H11": {"status": "AWAITING_PUBLIC_INPUT", "signal": None}})))
    # a tampered snapshot (seal no longer matches) and a live-posture snapshot are both refused
    tampered = _seal(_posture(schema="apex.mt5_demo_desk.v1", session_desk={
        "status": "DEV_DIAGNOSTIC_ETF_PROXY", "base": {"s1_gated_overnight": {"sharpe": "-0.3631"}}}))
    tampered["session_desk"]["base"]["s1_gated_overnight"]["sharpe"] = "3.9999"
    _write(state / "mt5_demo_desk.json", tampered)
    _write(state / "prediction_weather_live_edge.json", _seal({
        "schema": "apex.prediction_weather_live_edge.v1", "paper_shadow_only": True, "live_order_capable": True, "summary": {}}))
    # --- live paper books
    _write(state / "paper" / "live_edge_book" / "book_state.json", {
        "schema_version": "APEX_LIVE_EDGE_BOOK_V4", "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False,
        "as_of_utc": fresh, "nav_usd": "237456.86", "net_pnl_usd": "37456.86", "return_pct": 18.73, "starting_capital_usd": "200000.00",
        "extracted_profit_vault_usd": "3149.99", "fills_total": 443, "win_rate_pct": 61.9, "active_families_count": 3,
        "open_positions_count": 3,
        "by_family": [
            {"family": "LIQUIDATION_REBOUND", "net_pnl_usd": "-222.78", "open_count": 0, "closed_count": 6, "funding_usd": "0.00",
             "open_notional_usd": "0.00", "bandit_scale": 0.0, "promotion_status": "THROTTLED_BLEEDER"},
            {"family": "HL_ORACLE_MARK_MEANREV", "net_pnl_usd": "162.14", "open_count": 0, "closed_count": 4, "funding_usd": "0.00",
             "open_notional_usd": "0.00", "bandit_scale": 1.75, "promotion_status": "OUTPERFORMING"},
            {"family": "<script>alert(1)</script>", "net_pnl_usd": "1.00", "promotion_status": "INCUBATING"},
        ]})
    _write(state / "paper" / "hyperlend_keeper" / "latest.json", {
        "engine_role": "READ_ONLY_LIQUIDATION_INDEXER", "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False,
        "as_of_utc": fresh, "counts": {"active_debt_positions": 61, "liquidatable_now": 0, "total_monitored_debt_usd": 3183035.62,
                                       "borrower_wallet": "should never be copied"}})
    _write(state / "paper" / "edge_scanner" / "latest.json", {
        "engine_role": "READ_ONLY_PUBLIC_SCANNER", "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False,
        "as_of_utc": fresh, "counts": {"hl_markets_scanned": 235, "cross_venue_spreads": 12}})
    _write(state / "paper" / "mev_measured" / "sessions.json", {
        "schema": "apex.mev_measured_capture.v1", "updated_utc": _iso(NOW_DT - timedelta(days=4)),
        "sessions": [{"scans_ok": 179, "hurdle_beat_scans": 0, "executed": 0, "would_capture_usd": 0.0, "armed": False,
                      "source": "C:/Users/someone/apex-wt/state/paper/mev_bot"}]})
    (state / "paper" / "sol_jito_bot" / "replays").mkdir(parents=True)
    _write(state / "paper" / "hygiene_audit.json", {"as_of_utc": _iso(NOW_DT - timedelta(days=6)), "mode": "AUDIT"})
    return state


@pytest.fixture(scope="module")
def w46_snapshot(w46_state: Path, tmp_path_factory: pytest.TempPathFactory) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    before = _fingerprint(w46_state)
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path_factory.mktemp("w46b_nodata") / "absent", state_dir=w46_state, now_ms=NOW_MS,
        include_cost_stress=False, include_causality_proof=False)
    return snap, before, _fingerprint(w46_state)


@pytest.fixture(scope="module")
def ci_snapshot(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Any]:
    missing = tmp_path_factory.mktemp("w46b_ci") / "nothing"
    return L.build_strategy_performance_ledger_snapshot(
        data_dir=missing, state_dir=missing / "no_state", now_ms=NOW_MS, include_cost_stress=False, include_causality_proof=False)


def _rows(snap: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {r["strategy_id"]: r for r in snap["strategy_rows"]}


# --------------------------------------------------------------------------------------------- 1. ledger
def test_seal_reverification_is_byte_exact_and_float_free() -> None:
    body = _seal(_posture(schema="apex.x.v1", a=1e-05, b=0.1, c=[1, 2.50, "x"], d={"z": True, "y": None}))
    text = json.dumps(body, indent=3)  # pretty-printed on disk, compact when sealed
    obj = json.loads(text, parse_float=L._NumTok)
    assert L._seal_ok(obj) and L._canon_seal({"a": obj["a"]}, True) == '{"a":1e-05}'
    obj["c"][0] = 2
    assert not L._seal_ok(obj)
    assert not L._seal_ok({"snapshot_sha256": "0" * 64}) and not L._seal_ok({})


def test_ledger_is_read_only_sealed_and_viewer_safe(w46_snapshot: Any) -> None:
    snap, before, after = w46_snapshot
    assert before == after, "the ledger must never write, create or delete anything"
    assert L.verify_ledger_snapshot(snap)
    bad = json.loads(json.dumps(snap))
    bad["strategy_rows"][3]["performance_verdict"] = "PROMOTION_BARS_MET_PENDING_FORWARD_TEST"
    assert not L.verify_ledger_snapshot(bad)
    assert find_viewer_safety_violations(snap) == []
    text = json.dumps(snap, allow_nan=False, sort_keys=True)
    assert not any(isinstance(x, float) for x in _walk(snap))
    for needle in ("http://", "https://", "C:\\", "C:/", "/Users/", "AppData", "0x", "BEGIN PRIVATE", "state/mainnet",
                   "should never be copied", "<script"):
        assert needle not in text, needle
    assert text.isascii()


def test_engine_snapshots_are_seal_posture_and_schema_gated(w46_snapshot: Any) -> None:
    snap, _, _ = w46_snapshot
    status = {e["artifact"]: e["status"] for e in snap["source_artifacts"]}
    for name in ("missed_frontiers_f01_f08.json", "hl_kalman_statarb.json", "meme_m7_m10_expansion.json", "liq_oracle_desk.json",
                 "atomic_flash_loan_engine.json", "detective_file_h1_h16.json"):
        assert status[name] == "LOADED_SEAL_VERIFIED", name
    assert status["mt5_demo_desk.json"] == "REFUSED_SEAL_NOT_VERIFIED"
    assert status["prediction_weather_live_edge.json"] == "REFUSED_SCHEMA_OR_PAPER_POSTURE"
    assert status["tomorrow_launch_manifest.json"] == "ABSENT"
    listed = {e["snapshot"]: e for e in snap["engine_snapshot_evidence"]}
    assert set(listed) == {s.key for s in L.ENGINE_SNAPSHOT_SPECS} and len(listed) == 23
    assert listed["missed_frontiers_f01_f08"]["status"] == "LOADED_SEAL_VERIFIED"
    assert listed["mt5_demo_desk"]["status"] == "NOT_LOADED_SEE_SOURCE_ARTIFACTS"
    rows = _rows(snap)
    # the refused tampered snapshot is never used: its "3.9999" Sharpe appears nowhere
    assert "3.9999" not in json.dumps(snap)
    assert rows["sessions.session_desk"]["performance_verdict"] == L.VERDICT_NOT_YET
    assert rows["sessions.session_desk"]["evidence_detail"] == {}


def test_real_data_family_snapshot_rows_are_measured_not_mislabelled(w46_snapshot: Any) -> None:
    rows = _rows(w46_snapshot[0])
    for sid in ("strategies.options_vol_surface", "strategies.rough_vol_variance_arb", "strategies.gamma_scalp_funding_arb"):
        r = rows[sid]
        assert r["data_provenance"] == L.PROV_PERSISTED and r["performance_verdict"] == L.VERDICT_FAILS
        assert r["evaluation_fidelity"] == L.FID_FAMILY_SNAPSHOT and r["oos_sharpe"] == "-1.6935"
        assert r["upgraded_sharpe"] is None and r["live_paper_pnl_usd"] is None
        assert "not this module's own code path" in r["plain_english_perf_note"]
        det = r["evidence_detail"]["engine_snapshots"][0]
        assert det["seal_verified"] is True and det["is_realized_pnl"] is False and det["sub_record"] == "F07"
    k = rows["strategies.kalman_ecosystem_pairs_alpha"]
    assert k["performance_verdict"] == L.VERDICT_FAILS and k["oos_sharpe"] == "-1.6191" and k["max_dd_pct"] == "16.15"


def test_model_shadow_and_awaiting_snapshots_claim_no_edge(w46_snapshot: Any) -> None:
    rows = _rows(w46_snapshot[0])
    intent = rows["strategies.intent_rfq_solver"]
    assert intent["data_provenance"] == L.PROV_SUBSYSTEM and intent["performance_verdict"] == L.VERDICT_MODEL
    liq = rows["liq_desk.cascade_and_radar"]
    assert liq["evaluation_fidelity"] == L.FID_OWN_SNAPSHOT and "its own sealed engine snapshot" in liq["plain_english_perf_note"]
    assert rows["strategies.liquidation_cascade"]["evaluation_fidelity"] == L.FID_FAMILY_SNAPSHOT
    assert rows["strategies.flashloan_master_engine"]["evidence_detail"]["engine_snapshots"][0]["counters"]["EXECUTE_SHADOW"] == 19
    for sid in ("meme_desk.m7_m10_expansion_engine", "strategies.index_rebalance_xyz"):
        r = rows[sid]
        assert r["data_provenance"] == L.PROV_NONE and r["performance_verdict"] == L.VERDICT_AWAITING
        assert r["evidence_detail"]["awaiting_feed"] in r["plain_english_perf_note"]
    for r in rows.values():
        if r["performance_verdict"] in (L.VERDICT_MODEL, L.VERDICT_AWAITING):
            assert all(r[k] is None for k in METRIC_KEYS), r["strategy_id"]


def test_retired_rows_are_never_shown_as_not_yet_backtested(w46_snapshot: Any) -> None:
    snap = w46_snapshot[0]
    rows = _rows(snap)
    retired = [r for r in snap["strategy_rows"] if r["category"] == L.CAT_RETIRED]
    assert len(retired) >= 20
    for r in retired:
        assert r["performance_verdict"] != L.VERDICT_NOT_YET and r["data_provenance"] != L.PROV_NONE, r["strategy_id"]
        assert r["closed_reason"], r["strategy_id"]
    fp = rows["strategies.funding_persistence"]
    assert fp["data_provenance"] == L.PROV_RETIRED and fp["performance_verdict"] == "RETIRED_LAB_STILL_FAILED_CONFIRMED"
    assert (fp["baseline_sharpe"], fp["upgraded_sharpe"], fp["oos_sharpe"]) == ("0.4285", "-0.2546", "-1.7907")
    assert fp["dsr"] == "0.0000" and fp["pbo"] == "0.2341" and fp["trade_count"] == 11742
    lab = fp["evidence_detail"]["retired_resurrection_lab"]
    assert lab["lab_verdict"] == "STILL_FAILED_CONFIRMED" and lab["ledger_rule_verdict"] == "UPGRADE_DOES_NOT_HELP"
    comp = rows["gold_sar.study"]
    assert comp["performance_verdict"] == L.VERDICT_ARCHIVED and comp["data_provenance"] == L.PROV_RETIRED
    assert comp["evidence_detail"]["retired_resurrection_lab"]["companion_of"] == "gold_sar.engine"
    assert all(comp[k] is None for k in METRIC_KEYS)
    archived = [r for r in retired if r["data_provenance"] == L.PROV_ARCHIVED]
    assert archived and all(r["performance_verdict"] == L.VERDICT_ARCHIVED for r in archived)
    assert all(all(r[k] is None for k in METRIC_KEYS) for r in archived)
    assert snap["retired_lab"] == {"entries_loaded": 2, "entries_skipped_unparseable": 1, "status": "LOADED"}
    assert snap["completeness_summary"]["retired_rows_labelled_not_yet_backtested"] == 0


def test_live_family_tape_and_scanner_evidence(w46_snapshot: Any) -> None:
    rows = _rows(w46_snapshot[0])
    rb = rows["alpha.liquidation_cascade_rebound"]
    assert rb["data_provenance"] == L.PROV_PAPER and rb["performance_verdict"] == L.VERDICT_BLEEDER
    assert rb["live_paper_pnl_usd"] == "-222.78" and rb["evaluation_fidelity"] == L.FID_FAMILY_TAPE
    assert all(rb[k] is None for k in SHARPE_KEYS) and "auto-blocked bleeder" in rb["plain_english_perf_note"]
    om = rows["strategies.oracle_index_mark_arb"]
    assert om["performance_verdict"] == "LIVE_PAPER_POSITIVE" and om["live_paper_pnl_usd"] == "162.14"
    assert om["evidence_detail"]["live_edge_family"]["bandit_scale"] == "1.75"
    dl = rows["strategies.defi_liquidation_keeper"]
    assert dl["performance_verdict"] == L.VERDICT_SCANNER and dl["data_provenance"] == L.PROV_PAPER
    assert dl["evidence_detail"]["live_scanner"]["counters"]["active_debt_positions"] == 61
    assert dl["evidence_detail"]["engine_snapshots"][0]["sub_record"] == "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ"


def test_paper_rows_report_telemetry_instead_of_empty_no_pnl(w46_snapshot: Any) -> None:
    snap = w46_snapshot[0]
    rows = _rows(snap)
    hk = rows["paper_book.hyperlend_keeper"]
    assert hk["performance_verdict"] == L.VERDICT_SCANNER and hk["live_paper_pnl_usd"] is None
    assert "active debt positions 61" in hk["plain_english_perf_note"]
    assert "borrower_wallet" not in hk["evidence_detail"]["telemetry"]["counters"]
    assert rows["paper_book.edge_scanner"]["performance_verdict"] == L.VERDICT_SCANNER
    leb = rows["paper_book.live_edge_book"]
    assert leb["performance_verdict"] == "LIVE_PAPER_POSITIVE" and "extracted profit vault 3149.99 USD" in leb["plain_english_perf_note"]
    assert leb["evidence_detail"]["family_count"] == 2  # the hostile family label is dropped, never rendered
    assert rows["paper_book.mev_measured"]["performance_verdict"] == L.VERDICT_ARCHIVED_RUN
    assert rows["paper_book.sol_jito_bot"]["performance_verdict"] == L.VERDICT_UNINIT
    hy = rows["paper_book.hygiene_audit"]
    assert hy["performance_verdict"] == L.VERDICT_INFRA and hy["data_provenance"] == L.PROV_INFRA
    summ = snap["completeness_summary"]
    assert summ["paper_rows_no_pnl_reported"] == 0 and summ["paper_rows_live_scanner_telemetry"] == 2
    assert summ["engine_snapshots_loaded"] == 6 and summ["live_edge_families_loaded"] == 2


def test_honesty_invariants_hold_for_every_row(w46_snapshot: Any, ci_snapshot: Dict[str, Any]) -> None:
    for snap in (w46_snapshot[0], ci_snapshot):
        for r in snap["strategy_rows"]:
            assert r["data_provenance"] in L.DATA_PROVENANCE_TAGS
            assert len(r["performance_verdict"]) <= 48, r["performance_verdict"]  # apex/app/data.py summary key cap
            if r["performance_verdict"] in NO_SHARPE_VERDICTS or r["data_provenance"] in (L.PROV_NONE, L.PROV_ARCHIVED):
                assert all(r[k] is None for k in SHARPE_KEYS), r["strategy_id"]
            if r["data_provenance"] not in APP_PROVENANCE_WHITELIST:
                assert r["data_provenance"] == L.PROV_ARCHIVED and r["category"] == L.CAT_RETIRED
            assert r["plain_english_perf_note"].strip()


def test_ci_snapshot_without_state_stays_honest(ci_snapshot: Dict[str, Any]) -> None:
    s = ci_snapshot
    assert L.verify_ledger_snapshot(s)
    summ = s["completeness_summary"]
    assert summ["engine_snapshots_loaded"] == 0 and summ["live_edge_families_loaded"] == 0
    assert summ["retired_rows_labelled_not_yet_backtested"] == 0
    retired = [r for r in s["strategy_rows"] if r["category"] == L.CAT_RETIRED and r["performance_verdict"] == L.VERDICT_ARCHIVED]
    assert retired and all(r["data_provenance"] == L.PROV_ARCHIVED for r in retired)
    assert {e["status"] for e in s["source_artifacts"]} == {"ABSENT_NO_STATE_DIR"}
    awaiting = [r for r in s["strategy_rows"] if r["performance_verdict"] == L.VERDICT_AWAITING]
    assert awaiting and all(r["data_provenance"] == L.PROV_NONE for r in awaiting)


def test_two_builds_are_deterministic(w46_state: Path, tmp_path: Path) -> None:
    kw = dict(data_dir=tmp_path / "absent", state_dir=w46_state, now_ms=NOW_MS, include_cost_stress=False, include_causality_proof=False)
    a, b = L.build_strategy_performance_ledger_snapshot(**kw), L.build_strategy_performance_ledger_snapshot(**kw)
    assert a["snapshot_sha256"] == b["snapshot_sha256"]


def test_ledger_module_stays_pure() -> None:
    import ast
    tree = ast.parse(Path(L.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id != "float"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            assert not any(n.startswith("apex.live") for n in names)
    assert L.PAPER_SHADOW_ONLY is True and L.LIVE_ORDER_CAPABLE is False and L.SCHEMA == "apex.strategy_performance_ledger.v1"


def _real_state_dir() -> Path | None:
    env = os.environ.get("APEX_W46B_REAL_STATE_DIR")
    cand = Path(env) if env else ROOT / "state"
    return cand if (cand / "retired_resurrection_lab.json").is_file() else None


@pytest.mark.skipif(_real_state_dir() is None, reason="no real local state/ (set APEX_W46B_REAL_STATE_DIR to run)")
def test_real_local_state_completeness(tmp_path: Path) -> None:
    state = _real_state_dir()
    assert state is not None
    snap = L.build_strategy_performance_ledger_snapshot(
        data_dir=tmp_path / "absent", state_dir=state, include_cost_stress=False, include_causality_proof=False)
    assert L.verify_ledger_snapshot(snap) and find_viewer_safety_violations(snap) == []
    summ = snap["completeness_summary"]
    assert summ["retired_rows_labelled_not_yet_backtested"] == 0
    assert summ["not_yet_backtested_verdict_rows"] < 10
    assert summ["retired_rows_rescored_by_lab"] >= 15 and summ["engine_snapshots_loaded"] >= 10
    assert summ["rows_primary_engine_snapshot"] >= 10 and summ["live_edge_families_loaded"] >= 5
    by_prov = snap["summary"]["by_data_provenance"]
    assert L.PROV_ARCHIVED not in by_prov, "with the lab on disk every retired row is lab-backed"
    active_no_pnl = [r for r in snap["strategy_rows"] if r["category"] == L.CAT_PAPER
                     and r["lifecycle_status"] == "ACTIVE_LIVE_TICKING" and r["performance_verdict"] == L.VERDICT_NO_PNL
                     and r["strategy_id"].split(".", 1)[1] in L.PAPER_TELEMETRY_SPECS]
    assert active_no_pnl == []


# --------------------------------------------------------------------------------------------- 2. certifier
@pytest.fixture(scope="module")
def cert_payload() -> Dict[str, Any]:
    return B.build_benchmark_dashboard_payload()


def test_dashboard_has_no_missing_token_and_all_pillars_scored(cert_payload: Dict[str, Any]) -> None:
    text = json.dumps(cert_payload, allow_nan=False)
    assert re.search("missing", text, re.IGNORECASE) is None
    assert cert_payload["stack_count"] == 5
    for st in cert_payload["stacks"]:
        audit = st["pillar_audit"]
        assert audit["all_pillars_scored"] is True and audit["pillars_present"] == 10
        assert sum(audit["status_counts"].values()) == 10 and audit["absent_pillars"] == [] and audit["unknown_status_pillars"] == []
        for source in (st["pillar_scores"], st["certificate_report"]["pillar_scores"]):
            crisis = next(p for p in source if p["pillar_id"] == "crisis_shock_survival")
            assert crisis["metrics"]["uncovered_crisis_scenarios"] == []
            assert crisis["metrics"]["crisis_coverage_status"] == "COMPLETE"
            for p in source:
                assert p["status"] in B.PILLAR_STATUSES
                # unsoftened: the status still follows the unchanged score thresholds
                if p["hard_fail"] or p["score"] < 50.0:
                    assert p["status"] == "FAIL"
                elif p["conditional_cap"] or p["score"] < 70.0:
                    assert p["status"] == "CONDITIONAL"
                else:
                    assert p["status"] == "PASS"
    grades = {st["strategy_id"]: (st["grade"], st["verdict"]) for st in cert_payload["stacks"]}
    # W62 F7: the five preview stacks run on simulated returns: no grade and no certified verdict is ever printed.
    assert grades and all(g == ("PREVIEW", "PREVIEW_SYNTHETIC") for g in grades.values()), grades


def test_incomplete_crisis_coverage_still_caps_and_is_named_honestly(cert_payload: Dict[str, Any]) -> None:
    inputs = B._flagship_preview_inputs("2026-11-22T00:00:00Z")
    base = inputs[0]
    partial = dict(list(base.crisis_drawdowns.items())[:3])
    from dataclasses import replace
    rep = B.certify_strategy_or_stack(replace(base, crisis_drawdowns=partial), certified_at_utc="2026-11-22T00:00:00Z")
    crisis = next(p for p in rep.pillar_scores if p.pillar_id == "crisis_shock_survival")
    assert crisis.conditional_cap is True and crisis.status in ("CONDITIONAL", "FAIL")
    assert len(crisis.metrics["uncovered_crisis_scenarios"]) == 4 and crisis.metrics["crisis_coverage_status"] == "INCOMPLETE"
    assert any("Incomplete 7-crisis" in r and "uncovered 4" in r for r in rep.conditional_cap_reasons)
    assert re.search("missing", json.dumps(rep.to_dict()), re.IGNORECASE) is None
    ok, _ = B.verify_certificate_integrity(rep)
    assert ok


def test_pillar_audit_detects_absent_duplicate_and_unknown() -> None:
    good = [{"pillar_id": pid, "status": "PASS"} for pid in B.PILLAR_ORDER]
    assert B.audit_pillar_completeness(good)["all_pillars_scored"] is True
    broken = good[:8] + [{"pillar_id": B.PILLAR_ORDER[0], "status": "PASS"}, {"pillar_id": B.PILLAR_ORDER[9], "status": "???"}, "junk"]
    a = B.audit_pillar_completeness(broken)
    assert a["all_pillars_scored"] is False and a["absent_pillars"] == [B.PILLAR_ORDER[8]]
    assert a["duplicated_pillars"] == [B.PILLAR_ORDER[0]] and B.PILLAR_ORDER[9] in a["unknown_status_pillars"]


# --------------------------------------------------------------------------------------------- 3. Node VM
def _run_node(tmp_path: Path, script: str, payload: Any) -> Dict[str, Any]:
    js = tmp_path / "vm.js"
    js.write_text(script, encoding="utf-8")
    data = tmp_path / "payload.json"
    data.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
    r = subprocess.run([NODE, str(js), str(ARSENAL_JS), str(FRONTIER_JS), str(data)],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


VM_PRELUDE = r"""
const fs = require("fs"), vm = require("vm");
const errors = [];
const quietConsole = { log() {}, info() {}, warn() {}, debug() {}, error(...a) { errors.push(a.join(" ")); } };
function load(file, extra) {
  const ctx = Object.assign({ console: quietConsole, Math, Date, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, RegExp }, extra || {});
  ctx.window = ctx; ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
  return ctx;
}
const payload = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const inlineHandlers = (html) => (String(html).replace(/"[^"]*"/g, '""').replace(/'[^']*'/g, "''").match(/<[^>]*\son[a-z]+\s*=/gi) || []);
"""


@needs_node
def test_arsenal_scope_toggle_and_clean_certification(tmp_path: Path, cert_payload: Dict[str, Any]) -> None:
    hostile = "<img src=x onerror=alert(1)>"
    payload = {
        "proven_core": {
            "stacks": [{"id": "stack_core", "display_name": "Stack Core", "part_count": 4, "fully_tested": 4, "testnet": True}],
            "strategies": [
                {"id": "weekend_fade", "display_name": "Weekend Fade", "kind": "Trend", "tested": "passed", "honest_status": "PAPER SHADOW"},
                {"id": "carry_maker24", "display_name": "Carry Maker 24 " + hostile, "kind": "Carry", "tested": "failed",
                 "honest_status": "PAPER SHADOW"},
            ],
        },
        "frontier_catalog": [
            {"engine_id": "flashloan_master_engine", "display_name": "Flashloan Master", "category": "ALPHA_ARB", "wave": "Wave 9",
             "exists_on_disk": True, "line_count": 400, "honest_status": "RESEARCH CANDIDATE · PAPER_SHADOW_ONLY"},
            {"engine_id": "throne_breakout", "display_name": "Throne Breakout", "category": "ALPHA_ARB", "wave": "Legacy",
             "exists_on_disk": True, "line_count": 120, "honest_status": "RETIRED_ARCHIVED", "deployment_posture": "CLOSED_FAILED_ARCHIVED"},
        ],
        "benchmark_cert": dict(cert_payload, available=True),
    }
    broken = json.loads(json.dumps(cert_payload["stacks"][1]))
    broken["strategy_id"] = "legacy_stack"
    broken.pop("pillar_audit")
    broken["pillar_scores"][0].pop("status")
    crisis = next(p for p in broken["pillar_scores"] if p["pillar_id"] == "crisis_shock_survival")
    crisis["metrics"]["missing_scenarios"] = crisis["metrics"].pop("uncovered_crisis_scenarios")
    payload["benchmark_cert"]["stacks"] = payload["benchmark_cert"]["stacks"] + [broken]
    script = VM_PRELUDE + r"""
const A = load(process.argv[2]).ApexArsenal;
const listeners = {};
const host = { innerHTML: "", addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); }, removeEventListener() {} };
const ctrl = A.mountArsenalView(host, payload, {});
const click = (attr, val) => { const t = { getAttribute: (n) => (n === attr ? val : null), closest: (s) => (s === "[" + attr + "]" ? t : null) };
  for (const fn of listeners.click || []) fn({ target: t }); return host.innerHTML; };
const defHtml = host.innerHTML;
const stateDefault = ctrl.getState();
const allHtml = click("data-ar-scope", "all");
const backHtml = click("data-ar-scope", "launch");
const legacyHtml = click("data-ar-stack", "legacy_stack");
const rows = A.buildUnifiedArsenalRows(payload);
process.stdout.write(JSON.stringify({
  defHtml, allHtml, backHtml, legacyHtml, stateDefault, stateAfter: ctrl.getState(),
  compatAll: A.filterArsenalRows(rows, "ALL", "", false).length, launchOnly: A.filterArsenalRows(rows, "ALL", "", false, "launch").length,
  total: rows.length, audit: A.certPillarAudit(payload.benchmark_cert.stacks[0]), scopes: A.ENGINE_SCOPES,
  handlers: inlineHandlers(defHtml).concat(inlineHandlers(allHtml)), errors,
}));
"""
    out = _run_node(tmp_path, script, payload)
    assert out["errors"] == [] and out["handlers"] == []
    assert out["stateDefault"]["engineScope"] == "launch" and out["stateAfter"]["engineScope"] == "launch"
    assert out["scopes"] == ["launch", "all"]
    d, a = out["defHtml"], out["allHtml"]
    assert 'data-ar-scope-toggle="launch"' in d and "Active &amp; Launch-Ready" in d and "All Engines incl. Archived" in d
    assert 'data-ar-engine-row="carry_maker24"' not in d and 'data-ar-engine-row="throne_breakout"' not in d
    assert 'data-ar-engine-row="weekend_fade"' in d and 'data-ar-engine-row="flashloan_master_engine"' in d
    assert "2 archived (recorded failed studies) hidden, never deleted" in d and "launch-ready scope" in d
    assert 'data-ar-scope-toggle="all"' in a and 'data-ar-engine-row="carry_maker24"' in a and 'data-ar-engine-row="throne_breakout"' in a
    assert "<img src=x" not in a and "&lt;img src=x onerror=alert(1)&gt;" in a
    assert 'data-ar-engine-row="carry_maker24"' not in out["backHtml"]
    assert out["compatAll"] == out["total"] == 5 and out["launchOnly"] == 3
    # clean certification: every pillar status is PASS / CONDITIONAL / FAIL; never "MISSING", never a silent "OK"
    assert 'data-ar-pillar-audit="complete"' in d and "10/10 PILLARS SCORED" in d and "CRISES 7/7 COVERED" in d
    assert "MISSING" not in d.upper() and 'data-ar-pillar-status="OK"' not in d and "UNSCORED" not in d
    assert out["audit"]["allScored"] is True and out["audit"]["counts"]["UNSCORED"] == 0
    lg = out["legacyHtml"]
    assert 'data-ar-pillar-audit="incomplete"' in lg and "9/10 PILLARS SCORED" in lg and "1 NOT SCORED" in lg
    assert 'data-ar-pillar-status="UNSCORED"' in lg and "CRISES 7/7 COVERED" in lg and "MISSING" not in lg.upper()


def _gm_payload() -> Dict[str, Any]:
    return {
        "live_edge_book": {
            "available": True, "live_order_capable": False, "nav_usd": "237456.86", "net_pnl_usd": "37456.86", "return_pct": 18.73,
            "extracted_profit_vault_usd": "3149.99", "active_families_count": 6, "open_positions_count": 3, "fills_total": 443,
            "open_positions": [], "closed_trades": [],
            "by_family": [
                {"family": "LIQUIDATION_REBOUND", "net_pnl_usd": "-222.78", "closed_count": 6, "open_count": 0, "promotion_status": "THROTTLED_BLEEDER", "bandit_scale": 0.0},
                {"family": "SOLANA_DEX_ATOMIC_ARB", "net_pnl_usd": "642.57", "closed_count": 23, "open_count": 0, "promotion_status": "OUTPERFORMING", "bandit_scale": 1.75},
                {"family": "CROSS_VENUE_FUNDING_ARB", "net_pnl_usd": "49738.48", "closed_count": 0, "open_count": 45, "funding_usd": "37231.87", "promotion_status": "OUTPERFORMING"},
                {"family": "HYPEREVM_ATOMIC_FLASH_ARB", "net_pnl_usd": "5.52", "closed_count": 2, "open_count": 0, "promotion_status": "POSITIVE_LIVE"},
                {"family": "BUBBLEMAP_CLUSTER_ALPHA", "net_pnl_usd": "51.83", "closed_count": 0, "open_count": 6, "promotion_status": "POSITIVE_LIVE"},
                {"family": "<script>alert('x')</script>", "net_pnl_usd": "1.00", "closed_count": 1, "open_count": 0, "promotion_status": "INCUBATING"},
            ],
        },
        "max_profit_blueprint": {"available": True, "mainnet_armed": False, "groups": [
            {"capital_type": "GAS_ONLY (~$50 HYPE + 0.5 SOL)", "engines": [
                {"id": "V2_HYPERLEND_LIQ_KEEPER", "name": "HyperLend flash-liquidation keeper", "status": "DRY_RUN_READY"},
                {"id": "V1_SOLANA_KAMINO_JITO_ARB", "name": "Solana Kamino + Jito atomic", "status": "DRY_RUN_READY"}]},
            {"capital_type": "50/50 SPLIT EXCHANGE MARGIN", "engines": [{"id": "XARB", "name": "Cross-venue funding arb", "status": "DRY_RUN_READY"}]}]},
        "live_launch_hub": {"available": True, "security_and_readiness": {
            "lock_sealed": True, "locked_file_count": 18, "frozen_bundle_ready": True, "mainnet_armed": False}},
        "independent_multi_stack": {}, "verified_study": {}, "live_edge_scanner": {},
    }


@needs_node
def test_frontier_launch_readiness_badges_and_firewall(tmp_path: Path) -> None:
    script = VM_PRELUDE + r"""
const F = load(process.argv[3]).ApexFrontier;
const model = F.buildLaunchReadinessModel(payload);
const fam = {};
model.families.forEach(function (f) { fam[f.family] = f.badge; });
const owner = F.renderLaunchReadinessHtml(model, { owner: true });
const terminal = F.renderLaunchReadinessHtml(model, { owner: true, edition: "terminal" });
const viewer = F.renderLaunchReadinessHtml(model, { owner: true, viewer: true });
const nobody = F.renderLaunchReadinessHtml(model, {});
const empty = F.renderLaunchReadinessHtml(F.buildLaunchReadinessModel({}), { owner: true });
const host = { innerHTML: "" };
const mc = F.mountLaunchReadiness(host, payload, { owner: true });
const mounted = host.innerHTML;
mc.update({});
const afterUpdate = host.innerHTML;
mc.destroy();

function radarHost() {
  return { innerHTML: "", querySelector() { return null; }, querySelectorAll() { return []; } };
}
function docFor(role, edition) {
  return { querySelector(sel) { return sel.indexOf("apex-role") !== -1 ? { getAttribute() { return role; } } : null; },
           body: { classList: { contains() { return false; } }, dataset: { edition: edition } } };
}
const R0 = load(process.argv[3]).ApexFrontier;
const h0 = radarHost(); R0.mountEdgeCaseRadarAndOscilloscope(h0, payload, {});
const R1 = load(process.argv[3], { document: docFor("owner", "prime"), sessionStorage: { getItem() { return null; } } }).ApexFrontier;
const h1 = radarHost(); R1.mountEdgeCaseRadarAndOscilloscope(h1, payload, {});
const R2 = load(process.argv[3], { document: docFor("owner", "terminal"), sessionStorage: { getItem() { return null; } } }).ApexFrontier;
const h2 = radarHost(); R2.mountEdgeCaseRadarAndOscilloscope(h2, payload, {});
process.stdout.write(JSON.stringify({
  fam, owner, terminal, viewer, nobody, empty, mounted, afterUpdate, source: model.source, botCount: model.tier0.botCount,
  lock: model.tier0.mevLockVerified, badges: F.LAUNCH_BADGES, radarAnon: h0.innerHTML, radarOwner: h1.innerHTML, radarTerminal: h2.innerHTML,
  handlers: inlineHandlers(owner).concat(inlineHandlers(h1.innerHTML)), errors,
}));
"""
    out = _run_node(tmp_path, script, _gm_payload())
    assert out["errors"] == [] and out["handlers"] == []
    fam = out["fam"]
    assert fam["LIQUIDATION_REBOUND"] == "AUTO-BLOCKED BLEEDER"
    assert fam["SOLANA_DEX_ATOMIC_ARB"] == "LAUNCH READY (ZERO-CAP)" and fam["HYPEREVM_ATOMIC_FLASH_ARB"] == "LAUNCH READY (ZERO-CAP)"
    assert fam["CROSS_VENUE_FUNDING_ARB"] == "LAUNCH READY (ON ACCOUNT)"
    assert fam["BUBBLEMAP_CLUSTER_ALPHA"] == "INCUBATING (SHADOW)", "no closed fills: evidence-gated, never launch-ready"
    assert fam["KALMAN_ECOSYSTEM_PAIRS"] == "INCUBATING (SHADOW)"  # catalogued vector with no fills yet
    assert out["source"] == "DERIVED_FROM_OWNER_PAYLOAD" and out["botCount"] == 2 and out["lock"] == 18
    o = out["owner"]
    assert 'data-v46-launch-readiness="1"' in o and "TOMORROW GO-LIVE &amp; ZERO-COLLATERAL LAUNCH READINESS" in o
    assert "TIER 0 · ZERO-COLLATERAL LAUNCH STRIP" in o and "$0" in o and "18 files locked" in o and "Tokyo bundle packed" in o
    assert re.search(r'data-v46-family="LIQUIDATION_REBOUND">.*?AUTO-BLOCKED BLEEDER', o)
    assert "-FAMILY LAUNCH PROMOTION MATRIX" in o and "mainnet DISARMED" in o and "no real money has traded" in o
    assert "<script" not in o.lower() and "&lt;script&gt;" in o.lower()
    for fw in (out["terminal"], out["viewer"], out["nobody"]):
        assert 'data-v46-launch-readiness="firewalled"' in fw
        for leak in ("LIQUIDATION", "SOLANA", "$0", "vault", "18 files", "HyperLend"):
            assert leak not in fw
    assert 'data-v46-launch-readiness="empty"' in out["empty"]
    assert 'data-v46-launch-readiness="1"' in out["mounted"] and 'data-v46-launch-readiness="empty"' in out["afterUpdate"]
    # embedded in the radar mount: the 20-family scoreboard gains a launch gate; the card itself is owner-only
    for html in (out["radarAnon"], out["radarOwner"], out["radarTerminal"]):
        assert 'data-v23-live-edge-book="1"' in html and "Launch Gate" in html
        assert 'data-v46-badge="AUTO-BLOCKED BLEEDER"' in html
    assert 'data-v46-launch-readiness="1"' in out["radarOwner"]
    assert "data-v46-launch-readiness" not in out["radarAnon"] and "data-v46-launch-readiness" not in out["radarTerminal"]


def test_js_static_contracts() -> None:
    for path in (ARSENAL_JS, FRONTIER_JS):
        src = path.read_text(encoding="utf-8")
        assert not re.search(r"https?://", src), path.name
        assert "eval(" not in src and "new Function" not in src
        assert not re.search(r"(?<![\w-])on(?:click|error|load|mouseover|change|input|submit|focus|blur)\s*=", src), path.name
    if NODE:
        for path in (ARSENAL_JS, FRONTIER_JS):
            r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            assert r.returncode == 0, r.stderr


def test_owned_files_are_lane_a() -> None:
    verdict = LG.evaluate_paths(OWNED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
