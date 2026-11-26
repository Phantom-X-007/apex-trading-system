"""Cross-engine replay, provenance and fail-closed integration checks."""

import copy
import json
import subprocess
import sys
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path

import pytest

from apex.intel_aggregator import aggregate_institutional_intel, intel_digest_series, verify_intel_summary
from apex.replay_harness import prove_causality
from apex.vol_surface_engine import snapshot_json
from scripts import refresh_all_intel as refresh

NOW = 1_800_000_000_000
ROOT = Path(__file__).resolve().parents[1]


def resign(name, doc):
    doc.pop("snapshot_sha256", None)
    if name == "portfolio_risk":
        doc["summary"].pop("snapshot_sha256", None)
    body = snapshot_json(doc) if name == "vol_surface" else json.dumps(
        doc, sort_keys=True, separators=(",", ":"), ensure_ascii=name != "tenant_entitlements",
    )
    digest = sha256(body.encode()).hexdigest()
    doc["snapshot_sha256"] = digest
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
    assert len(doc["upstreams"]) == 10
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
