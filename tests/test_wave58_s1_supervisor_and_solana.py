"""Wave 58 Stage 1 regression coverage for DR report provenance and launch defaults."""

import copy
import hashlib
import json
from decimal import Decimal

import pytest

from apex import dr_drill_verifier as drills
from apex import tuesday_golive_preflight as preflight
from apex import zero_capital_orchestrator as orchestrator


@pytest.fixture(scope="module", autouse=True)
def _dr_behaviour_drills_once():
    """R-043: every DR snapshot carries the five behaviour drills, which run the real mainnet loop and carry runner (~5 s). They run
    once, for real, per module here; each snapshot this module builds reuses that report."""
    report = drills.behaviour.run_behaviour_drills()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(drills.behaviour, "run_behaviour_drills", lambda root=None: copy.deepcopy(report))
        yield


@pytest.mark.parametrize("extra", [{}, {"provenance": "live", "is_sample": False, "fixture": False}])
def test_fresh_builtin_dr_sample_cannot_pass(tmp_path, extra):
    now = drills.SAMPLE_NOW_MS + 360_000
    report = drills.build_dr_drill_snapshot(drills.sample_fixtures(now), now_ms=now)
    report.update(extra)
    report["content_sha256"] = hashlib.sha256(
        preflight._canonical_json({key: value for key, value in report.items() if key != "content_sha256"})
    ).hexdigest()
    path = tmp_path / "dr_drill.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    ok, _, summary = preflight._evaluate_dr_drill_file(path, now_ms=now)
    assert not ok
    assert summary["verified"] and summary["is_sample"]


@pytest.mark.parametrize("metadata", [{"provenance": "sample"}, {"is_sample": True}, {"fixture": "offline"}])
def test_dr_provenance_rejects_explicit_fixture_marks(tmp_path, metadata):
    now = drills.SAMPLE_NOW_MS + 360_000
    inputs = drills.sample_fixtures(now)
    inputs[drills.DR1]["gas_wallet_hype_usd"] = "76"
    report = drills.build_dr_drill_snapshot(inputs, now_ms=now)
    report.pop("content_sha256")
    report.update(metadata)
    report["content_sha256"] = hashlib.sha256(preflight._canonical_json(report)).hexdigest()
    path = tmp_path / "dr_drill.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    ok, _, summary = preflight._evaluate_dr_drill_file(path, now_ms=now)
    assert not ok
    assert summary["verified"] and summary["is_sample"]


def test_default_hype_gas_floor_is_half_a_token():
    assert orchestrator.OrchestratorConfig().min_gas_floor_hype == Decimal("0.50")
