"""Cross-engine replay, provenance and fail-closed integration checks."""

import copy
import json
import subprocess
import sys
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from apex.intel_aggregator import (
    _FEEDS,
    _strip_sql_volatile,
    aggregate_institutional_intel,
    intel_digest_series,
    verify_intel_summary,
)
from apex.replay_harness import prove_causality
from apex.vol_surface_engine import snapshot_json
from scripts import refresh_all_intel as refresh

NOW = 1_800_000_000_000
ROOT = Path(__file__).resolve().parents[1]
LEGACY_TEN_FEEDS = frozenset({
    "ops_sentinel", "telemetry_spine", "oev_oracle", "multi_exec", "vol_surface",
    "tca_report", "portfolio_risk", "onchain_flow", "tenant_entitlements", "catalog_manifest",
})


def resign(name, doc):
    feed = _FEEDS[name]
    if not feed.stamped:
        return
    doc.pop(feed.hash_field, None)
    if name == "portfolio_risk":
        doc["summary"].pop("snapshot_sha256", None)
    payload = _strip_sql_volatile(doc) if name == "sql_workbench" else doc
    body = snapshot_json(payload) if name == "vol_surface" else json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=name != "tenant_entitlements",
    )
    digest = sha256(body.encode()).hexdigest()
    doc[feed.hash_field] = digest
    if name == "portfolio_risk":
        doc["summary"]["snapshot_sha256"] = digest


@pytest.fixture(scope="module")
def sample():
    return refresh.offline_snapshots(NOW)


@pytest.fixture
def calm(sample):
    docs = copy.deepcopy(sample)
    ops = docs["ops_sentinel"]
    ops.update(status="OK", errors=[], alerts=[], alert_count=0)
    telemetry = docs["telemetry_spine"]
    telemetry.update(errors=[], funding_spreads=[])
    telemetry["hip3_dislocations"]["markets"] = []
    oev = docs["oev_oracle"]
    oev["summary"].update(status="OK", max_dispersion_bp="0")
    oev["errors"] = []
    vol = docs["vol_surface"]
    vol["summary"].update(regime="POSITIVE_GAMMA_PIN", term_structure_alert=False)
    vol["rejections"] = []
    tca = docs["tca_report"]
    tca["summary"]["toxicity_alert"] = False
    tca["rejections"] = []
    portfolio = docs["portfolio_risk"]
    portfolio["summary"].update(risk_grade="A", survived_crises_count=7, crises_total=7,
                                liquidation_vulnerable_venues=[])
    onchain = docs["onchain_flow"]
    onchain["summary"].update(status="OK", depeg_alerts=[], bank_run_alerts=[],
                              utilization_crunch_alerts=[], tvl_exodus_alerts=[])
    docs["multi_exec"]["warnings"] = []
    # Calm Wave 7-11 snapshots
    docs["sor_plan"]["summary"]["unfilled_order_count"] = 0
    docs["sor_plan"]["rejections"] = []
    docs["liq_squeeze_radar"]["summary"].update(status="OK", imminent_squeeze_count=0, long_cascade_count=0)
    for row in docs["liq_squeeze_radar"]["markets"]:
        row["regime"] = "BALANCED"
    docs["liq_squeeze_radar"]["rejections"] = []
    docs["sql_workbench"]["warnings"] = []
    docs["prediction_arb"]["summary"]["rejections"] = []
    docs["prime_admin"]["signoff_verdict"] = "READY_FOR_SIGNOFF"
    docs["prime_admin"]["reconciliation"].update(recon_status="CLEAN", crit_break_count=0)
    docs["prime_admin"]["accounting_errors"] = []
    docs["prime_admin"]["rejections"] = []
    docs["alpha_combiner"]["portfolio_metrics"].update(flatten_enforced=False, reduce_only_enforced=False)
    docs["alpha_combiner"]["rejections"] = []
    docs["regime_detector"].update(regime="TRENDING_CALM", fail_closed=False, turbulence_spike=False, rejections=[])
    docs["compliance_surveillance"]["summary"].update(
        compliance_verdict="CLEAR", wash_alerts=0, spoofing_alerts=0,
        marking_close_alerts=0, three_plane_breaches=0, blocked_openings=0,
    )
    docs["compliance_surveillance"]["surveillance_alerts"] = []
    docs["compliance_surveillance"]["rejections"] = []
    docs["treasury_yield"]["summary"].update(
        liquidity_floor_met=True, current_liquidity_floor_met=True, stressed_venues=[],
    )
    docs["treasury_yield"]["rejections"] = []
    docs["funding_basis"]["risk_warnings"] = []
    docs["mm_quoting"]["summary"].update(reduce_only_markets=0, risk_warning_count=0)
    docs["mm_quoting"]["risk_warnings"] = []
    docs["margin_tier"]["summary"]["worst_survival_grade"] = "SAFE"
    for scenario in docs["margin_tier"]["cascade_stress"]["scenarios"]:
        scenario["adl_triggered"] = False
    docs["margin_tier"]["risk_warnings"] = []
    docs["factor_hedge"]["mandate_breaches"] = []
    docs["factor_hedge"]["risk_warnings"] = []
    docs["venue_sla"]["summary"]["state_counts"].update(CIRCUIT_OPEN=0, REDUCE_ONLY=0, DEGRADED=0)
    docs["venue_sla"]["failover_plan"]["global_routing_halt"] = False
    for venue in docs["venue_sla"]["failover_plan"]["venues"]:
        venue["state"] = "PRIMARY"
    docs["venue_sla"]["alerts"] = []
    for row in docs["counterparty_credit"]["counterparties"]:
        row.update(credit_rating="AAA", withdrawals_halted=False)
    for action in docs["counterparty_credit"]["rebalance_plan"]["actions"]:
        action["action"] = "HOLD"
    docs["counterparty_credit"]["alerts"] = []
    docs["options_hedger"]["summary"].update(
        telemetry_valid=True, short_gamma_convexity_flag=False, high_pin_risk_count=0, watch_pin_risk_count=0,
    )
    docs["options_hedger"]["risk_warnings"] = []
    docs["options_hedger"]["pin_risk_alerts"] = []
    for name in docs.keys() - {"ops_sentinel", "catalog_manifest"}:
        resign(name, docs[name])
    return docs


def test_calm_and_all_producer_digests(calm, sample):
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["defcon"] == "DEFCON_5_CALM"
    assert result["risk_score"] == "0"
    assert {row["status"] for row in result["upstreams"].values()} == {"OK"}
    assert all(len(row["sha12"]) == 12 for row in result["upstreams"].values())
    assert result["upstreams"]["ops_sentinel"]["integrity"] == "FINGERPRINTED"
    baseline = aggregate_institutional_intel(sample, now_ms=NOW)
    assert not {row["status"] for row in baseline["upstreams"].values()} & {"MISSING", "INVALID"}
    with localcontext() as ctx:
        ctx.prec = 3
        assert aggregate_institutional_intel(sample, now_ms=NOW) == baseline


def change(docs, name, **fields):
    docs[name]["summary"].update(fields)
    resign(name, docs[name])


def test_single_vertical_escalation(calm):
    change(calm, "vol_surface", regime="NEGATIVE_GAMMA_ACCEL")
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["defcon"] == "DEFCON_4_GUARDED"
    assert result["compound_alerts"] == []


@pytest.mark.parametrize("driver", ["oracle", "utilization", "depeg"])
def test_gamma_cascade(calm, sample, driver):
    change(calm, "vol_surface", regime="NEGATIVE_GAMMA_ACCEL")
    if driver == "oracle":
        change(calm, "oev_oracle", status="WARN", max_dispersion_bp="35")
    else:
        key = "utilization_crunch_alerts" if driver == "utilization" else "depeg_alerts"
        change(calm, "onchain_flow", status="CRIT", **{key: sample["onchain_flow"]["summary"][key]})
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert "COMPOUND_GAMMA_CASCADE" in result["compound_alerts"]


@pytest.mark.parametrize("alert", ["depeg_alerts", "bank_run_alerts"])
@pytest.mark.parametrize("risk", [{"survived_crises_count": 6}, {"liquidation_vulnerable_venues": ["venue"]}])
def test_collateral_cascade(calm, sample, alert, risk):
    change(calm, "onchain_flow", status="CRIT", **{alert: sample["onchain_flow"]["summary"][alert]})
    change(calm, "portfolio_risk", **risk)
    assert "COMPOUND_COLLATERAL_CONTAGION" in aggregate_institutional_intel(calm, now_ms=NOW)["compound_alerts"]


@pytest.mark.parametrize("driver", ["pin", "oracle"])
def test_execution_cascade(calm, sample, driver):
    change(calm, "tca_report", toxicity_alert=True)
    if driver == "pin":
        calm["telemetry_spine"]["funding_spreads"] = sample["telemetry_spine"]["funding_spreads"]
        resign("telemetry_spine", calm["telemetry_spine"])
    else:
        change(calm, "oev_oracle", status="CRIT", max_dispersion_bp="90")
    assert "COMPOUND_EXECUTION_TOXICITY" in aggregate_institutional_intel(calm, now_ms=NOW)["compound_alerts"]


def test_blind_cascade_missing_invalid_and_stale(calm):
    del calm["ops_sentinel"]
    calm["telemetry_spine"]["errors"].append({"error": "tampered"})
    calm["oev_oracle"]["generated_ms"] -= 86_400_000
    resign("oev_oracle", calm["oev_oracle"])
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert "COMPOUND_BLIND_TELEMETRY" in result["compound_alerts"]
    assert result["upstreams"]["ops_sentinel"]["status"] == "MISSING"
    assert result["upstreams"]["telemetry_spine"]["reason"] == "integrity"
    assert result["upstreams"]["oev_oracle"]["reason"] == "stale"
    assert not any(row["source"] in {"telemetry_spine", "oev_oracle"} for row in result["opportunities"])


def test_cross_vertical_emergency(calm, sample):
    change(calm, "vol_surface", regime="NEGATIVE_GAMMA_ACCEL")
    change(calm, "oev_oracle", status="CRIT", max_dispersion_bp="90")
    change(calm, "portfolio_risk", survived_crises_count=5)
    change(calm, "onchain_flow", status="CRIT",
           depeg_alerts=sample["onchain_flow"]["summary"]["depeg_alerts"])
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert set(result["compound_alerts"]) == {"COMPOUND_GAMMA_CASCADE", "COMPOUND_COLLATERAL_CONTAGION"}
    assert result["defcon"] == "DEFCON_1_EMERGENCY"
    assert result["recommended_posture"] == "EMERGENCY_HALT_OPENINGS_AND_REBALANCE"


@pytest.mark.parametrize("bad", [True, "NaN", "Inf", "1E+999999"])
def test_invalid_numeric_input_with_valid_hash(calm, bad):
    change(calm, "oev_oracle", max_dispersion_bp=bad)
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["upstreams"]["oev_oracle"]["status"] == "INVALID"


@pytest.mark.parametrize("raw", ["{", "null", '{"x":NaN}', '{"x":Infinity}', '{"x":1,"x":2}'])
def test_unreadable_inputs_are_invalid(tmp_path, raw):
    path = tmp_path / refresh.SNAPSHOT_FILES["oev_oracle"]
    path.write_text(raw, encoding="utf-8")
    result = aggregate_institutional_intel(refresh.load_snapshots(tmp_path), now_ms=NOW)
    assert result["upstreams"]["oev_oracle"]["status"] == "INVALID"


@pytest.mark.parametrize("key", ["Customer-Order", "privateKey", "client_orders", "accessToken", "wallet_private_keys"])
def test_forbidden_nested_key_is_rejected(calm, key):
    calm["ops_sentinel"]["errors"] = [{key: "sensitive"}]
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["upstreams"]["ops_sentinel"]["status"] == "INVALID"
    assert "sensitive" not in json.dumps(result)


def test_board_and_summary_integrity(sample):
    docs = copy.deepcopy(sample)
    address = "0x" + "1a" * 20
    next(row for row in docs["telemetry_spine"]["funding_spreads"] if row["hl_cap_pin"])["coin"] = address
    resign("telemetry_spine", docs["telemetry_spine"])
    docs["catalog_manifest"]["root"] = "C:/private-data/host"
    result = aggregate_institutional_intel(docs, now_ms=NOW)
    board = result["opportunities"]
    assert [Decimal(row["score"]) for row in board] == sorted(
        (Decimal(row["score"]) for row in board), reverse=True,
    )
    assert {"HL_FUNDING_CAP_PIN", "HIP3_MARK_ORACLE_DISLOCATION", "OEV_LIQUIDATION_CLIFF",
            "INTERNAL_CROSSING", "TAIL_HEDGE_PUT", "SMART_MONEY_ACCUMULATION",
            "SMART_MONEY_DISTRIBUTION", "LICENSING"} <= {row["kind"] for row in board}
    assert address not in json.dumps(result)
    assert "0x1a1a" in json.dumps(result)
    assert "private-data" not in json.dumps(result)
    assert all(docs[name].get("snapshot_sha256", "no-stamp") not in json.dumps(result) for name in docs)
    assert verify_intel_summary(result)
    result["risk_score"] = "101"
    assert not verify_intel_summary(result)


def test_future_snapshot_and_replay_causality(calm, sample):
    future = aggregate_institutional_intel(calm, now_ms=NOW - 1)
    assert future["upstreams"]["oev_oracle"]["reason"] == "future"
    frames = [{"now_ms": NOW + i, "snapshots": docs}
              for i, docs in enumerate((calm, sample, {}, calm))]
    assert prove_causality(intel_digest_series, frames)["passed"]
    assert not prove_causality(lambda rows: intel_digest_series(rows)[-1:] * len(rows), frames)["passed"]


def test_offline_cli_writes_verifiable_summary(tmp_path):
    args = [sys.executable, "-X", "specialize=0", str(ROOT / "scripts/refresh_all_intel.py"),
            "--offline-only", "--state-dir", str(tmp_path), "--now-ms", str(NOW)]
    existing = tmp_path / "oev_oracle.json"
    existing.write_text("existing", encoding="utf-8")
    proc = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert len(proc.stdout.splitlines()) == 5
    path = tmp_path / "intel_summary.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["now_ms"] == NOW and doc["input_mode"] == "offline-sample"
    assert verify_intel_summary(doc)
    assert len(doc["upstreams"]) == len(refresh.SNAPSHOT_FILES)
    assert all(row["status"] not in {"INVALID", "MISSING"} for row in doc["upstreams"].values())
    assert existing.read_text(encoding="utf-8") == "existing"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["intel_summary.json", "oev_oracle.json"]


def test_saved_inputs_and_live_public_error_isolation(tmp_path, monkeypatch, sample):
    for name, doc in sample.items():
        wire = snapshot_json(doc) if name == "vol_surface" else json.dumps(doc)
        (tmp_path / refresh.SNAPSHOT_FILES[name]).write_text(wire, encoding="utf-8")

    def failing_oracle():
        raise OSError("sensitive transport detail")

    calls = []

    def public_telemetry():
        calls.append("telemetry")
        return sample["telemetry_spine"]

    monkeypatch.setattr(refresh, "_public_ops", lambda: sample["ops_sentinel"])
    monkeypatch.setattr(refresh, "_public_telemetry", public_telemetry)
    monkeypatch.setattr(refresh, "_public_oracle", failing_oracle)
    args = ["--state-dir", str(tmp_path), "--now-ms", str(NOW)]
    out = tmp_path / "intel_summary.json"
    assert refresh.main(args) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved == aggregate_institutional_intel(sample, now_ms=NOW)
    assert calls == []
    assert refresh.main([*args, "--live-public"]) == 0
    live_text = out.read_text(encoding="utf-8")
    live = json.loads(live_text)
    assert live["input_mode"] == "live-public" and calls == ["telemetry"]
    assert live["upstreams"]["oev_oracle"]["status"] == "INVALID"
    assert "sensitive transport detail" not in live_text
    assert live["upstreams"]["portfolio_risk"] == saved["upstreams"]["portfolio_risk"]
    assert verify_intel_summary(live)


def test_legacy_ten_engine_backwards_compatibility(calm):
    legacy_only = {name: calm[name] for name in LEGACY_TEN_FEEDS}
    result = aggregate_institutional_intel(legacy_only, now_ms=NOW)
    assert result["defcon"] == "DEFCON_5_CALM"
    assert result["risk_score"] == "0"
    assert result["compound_alerts"] == []
    assert result["recommended_posture"] == "NORMAL"
    assert result["metrics"]["risk_reductions_allowed"] is True
    for name in LEGACY_TEN_FEEDS:
        assert result["upstreams"][name]["status"] == "OK"
    for name in set(_FEEDS) - LEGACY_TEN_FEEDS:
        assert result["upstreams"][name]["status"] == "MISSING"
        assert result["upstreams"][name]["reason"] == "absent"
    assert verify_intel_summary(result)


@pytest.mark.parametrize("regime", ["CORRELATION_BREAKDOWN_CRISIS", "LIQUIDITY_CRUNCH"])
@pytest.mark.parametrize("options_driver", ["short_gamma", "high_pin"])
def test_regime_correlation_short_gamma_trap(calm, regime, options_driver):
    calm["regime_detector"]["regime"] = regime
    resign("regime_detector", calm["regime_detector"])
    if options_driver == "short_gamma":
        calm["options_hedger"]["summary"]["short_gamma_convexity_flag"] = True
    else:
        calm["options_hedger"]["summary"]["high_pin_risk_count"] = 1
        calm["options_hedger"]["risk_warnings"] = ["HIGH_PIN_RISK"]
    resign("options_hedger", calm["options_hedger"])
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert "REGIME_CORRELATION_SHORT_GAMMA_TRAP" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert Decimal(result["risk_score"]) >= Decimal(60)
    assert verify_intel_summary(result)


@pytest.mark.parametrize("trigger", ["default_watch", "evacuate_immediately", "bank_run_treasury_crunch"])
def test_counterparty_solvency_evacuation(calm, sample, trigger):
    if trigger == "default_watch":
        calm["counterparty_credit"]["counterparties"][0]["credit_rating"] = "DEFAULT_WATCH"
        resign("counterparty_credit", calm["counterparty_credit"])
    elif trigger == "evacuate_immediately":
        calm["counterparty_credit"]["rebalance_plan"]["actions"][0]["action"] = "EVACUATE_IMMEDIATELY"
        resign("counterparty_credit", calm["counterparty_credit"])
    else:
        change(calm, "onchain_flow", status="CRIT",
               bank_run_alerts=sample["onchain_flow"]["summary"]["bank_run_alerts"])
        change(calm, "treasury_yield", liquidity_floor_met=False)
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert "COUNTERPARTY_SOLVENCY_EVACUATION" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert result["metrics"]["evacuation_review_required"] is True
    assert result["metrics"]["new_risk_entries_blocked"] is True
    assert result["metrics"]["risk_reductions_allowed"] is True
    assert "EVACUATION_REVIEW" in result["recommended_posture"]
    assert verify_intel_summary(result)


@pytest.mark.parametrize("trigger", ["global_halt", "circuit_open", "critical_wash", "three_plane_breach"])
def test_execution_sla_compliance_freeze(calm, trigger):
    if trigger == "global_halt":
        calm["venue_sla"]["failover_plan"]["global_routing_halt"] = True
        resign("venue_sla", calm["venue_sla"])
    elif trigger == "circuit_open":
        calm["venue_sla"]["summary"]["state_counts"]["CIRCUIT_OPEN"] = 1
        calm["venue_sla"]["failover_plan"]["venues"][0]["state"] = "CIRCUIT_OPEN"
        resign("venue_sla", calm["venue_sla"])
    elif trigger == "critical_wash":
        calm["compliance_surveillance"]["summary"]["compliance_verdict"] = "ESCALATE_CRIT"
        calm["compliance_surveillance"]["summary"]["wash_alerts"] = 1
        calm["compliance_surveillance"]["surveillance_alerts"] = [
            {"code": "WASH_TRADE_ALERT", "severity": "CRIT", "symbol": "BTC", "venue": "hyperliquid"},
        ]
        resign("compliance_surveillance", calm["compliance_surveillance"])
    else:
        calm["compliance_surveillance"]["summary"]["three_plane_breaches"] = 1
        resign("compliance_surveillance", calm["compliance_surveillance"])
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert "EXECUTION_SLA_COMPLIANCE_FREEZE" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert result["metrics"]["new_risk_entries_blocked"] is True
    assert result["metrics"]["risk_reductions_allowed"] is True
    assert result["recommended_posture"] in {
        "REDUCE_ONLY_NEW_OPENINGS", "EMERGENCY_HALT_OPENINGS_AND_REBALANCE",
    }
    assert verify_intel_summary(result)


@pytest.mark.parametrize("margin_driver", ["emergency_deleverage", "adl_triggered"])
@pytest.mark.parametrize("squeeze_driver", ["SHORT_SQUEEZE_IMMINENT", "LONG_CASCADE_RISK"])
def test_margin_cascade_squeeze_contagion(calm, margin_driver, squeeze_driver):
    if margin_driver == "emergency_deleverage":
        calm["margin_tier"]["summary"]["worst_survival_grade"] = "EMERGENCY_DELEVERAGE"
    else:
        calm["margin_tier"]["cascade_stress"]["scenarios"][0]["adl_triggered"] = True
    resign("margin_tier", calm["margin_tier"])
    calm["liq_squeeze_radar"]["markets"][0]["regime"] = squeeze_driver
    if squeeze_driver == "SHORT_SQUEEZE_IMMINENT":
        calm["liq_squeeze_radar"]["summary"]["imminent_squeeze_count"] = 1
    else:
        calm["liq_squeeze_radar"]["summary"]["long_cascade_count"] = 1
    resign("liq_squeeze_radar", calm["liq_squeeze_radar"])
    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert "MARGIN_CASCADE_SQUEEZE_CONTAGION" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert Decimal(result["risk_score"]) >= Decimal(60)
    assert verify_intel_summary(result)


def test_wave7_11_fail_closed_corruption_and_blind_telemetry(calm):
    # 1. Tampered digest on sor_plan (plan_sha256)
    calm["sor_plan"]["summary"]["orders_planned"] = 99
    # 2. Stale options_hedger (content_sha256)
    calm["options_hedger"]["now_ms"] = NOW - 86_400_000
    resign("options_hedger", calm["options_hedger"])
    # 3. Future counterparty_credit (summary.now_ms)
    calm["counterparty_credit"]["summary"]["now_ms"] = NOW + 10_000
    resign("counterparty_credit", calm["counterparty_credit"])
    # 4. Unsafe mode on venue_sla
    calm["venue_sla"]["live_order_capable"] = True
    resign("venue_sla", calm["venue_sla"])
    # 5. Forbidden key on regime_detector
    calm["regime_detector"]["rejections"] = [{"privateKey": "leaked"}]
    resign("regime_detector", calm["regime_detector"])
    # 6. NaN numeric field on margin_tier
    calm["margin_tier"]["summary"]["oi_utilization"] = "NaN"
    resign("margin_tier", calm["margin_tier"])
    # 7. Non-finite float on sql_workbench
    calm["sql_workbench"]["sandbox_policy"]["timeout_s"] = float("inf")

    result = aggregate_institutional_intel(calm, now_ms=NOW)
    assert result["upstreams"]["sor_plan"]["status"] == "INVALID"
    assert result["upstreams"]["sor_plan"]["reason"] == "integrity"
    assert result["upstreams"]["options_hedger"]["reason"] == "stale"
    assert result["upstreams"]["counterparty_credit"]["reason"] == "future"
    assert result["upstreams"]["venue_sla"]["reason"] == "unsafe_mode"
    assert result["upstreams"]["regime_detector"]["reason"] == "forbidden_key"
    assert result["upstreams"]["margin_tier"]["reason"] == "payload"
    assert result["upstreams"]["sql_workbench"]["reason"] == "payload"
    assert "leaked" not in json.dumps(result)
    assert "COMPOUND_BLIND_TELEMETRY" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert verify_intel_summary(result)


def test_offline_write_snapshots_and_saved_reload(tmp_path):
    assert refresh.main([
        "--offline-only", "--write-snapshots", "--state-dir", str(tmp_path), "--now-ms", str(NOW),
    ]) == 0
    offline_summary = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert len(offline_summary["upstreams"]) == len(refresh.SNAPSHOT_FILES)
    assert all(row["status"] not in {"INVALID", "MISSING"} for row in offline_summary["upstreams"].values())
    for filename in refresh.SNAPSHOT_FILES.values():
        assert (tmp_path / filename).is_file()

    assert refresh.main(["--state-dir", str(tmp_path), "--now-ms", str(NOW)]) == 0
    saved_summary = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert saved_summary["input_mode"] == "saved"
    assert saved_summary["upstreams"] == offline_summary["upstreams"]
    assert saved_summary["defcon"] == offline_summary["defcon"]
    assert saved_summary["compound_alerts"] == offline_summary["compound_alerts"]
    assert verify_intel_summary(saved_summary)


def test_sql_workbench_skips_gracefully_when_unavailable(monkeypatch):
    from apex import sql_workbench

    def missing_duckdb(*_args, **_kwargs):
        raise ImportError("duckdb not installed")

    monkeypatch.setattr(sql_workbench, "build_workbench_snapshot", missing_duckdb)
    snaps = refresh.offline_snapshots(NOW)
    assert "sql_workbench" not in snaps
    assert len(snaps) == len(refresh.SNAPSHOT_FILES) - 1
    result = aggregate_institutional_intel(snaps, now_ms=NOW)
    assert result["upstreams"]["sql_workbench"]["status"] == "MISSING"
    assert result["upstreams"]["sql_workbench"]["reason"] == "absent"
    assert all(
        row["status"] not in {"INVALID", "MISSING"}
        for name, row in result["upstreams"].items()
        if name != "sql_workbench"
    )
    assert verify_intel_summary(result)
