"""Wave 62 A7 (Lane A): O3 per-protocol terms record is a hard gate for any non-shadow use; official OEV auctions recommended."""
from __future__ import annotations

import pytest

from apex.liq_desk import o3_oracle_lag_analyzer as o3

FRAMES = o3.build_offline_o3_sample_timeline(o3.SAMPLE_NOW_MS)       # 2026-11-29


def _actionable_frame():
    for frame in FRAMES:
        ob = frame["observations"][0]
        if o3.measure_oracle_lag_observation(ob, frame["now_ms"])["actionable"]:
            return frame
    raise AssertionError("sample timeline must hold an actionable row")


FRAME = _actionable_frame()
NOW = FRAME["now_ms"]


def actionable_obs():
    return FRAME["observations"][0]


def record(proto, **over):
    rec = dict(protocol=proto, terms_url="https://example.org/terms", terms_sha256="a" * 64, reviewed_by="owner",
               reviewed_date="2026-11-01", expiry_date="2027-11-01", oracle_latency_execution_permitted=True)
    rec.update(over)
    return rec


def test_shadow_is_unchanged_and_carries_the_recommended_path():
    row = o3.measure_oracle_lag_observation(actionable_obs(), NOW)
    assert row["actionable"] is True and row["use"] == "SHADOW" and row["tos_gate"]["allowed"] is True
    assert row["tos_review_flag"] is True and "recommended_path" in row


@pytest.mark.parametrize("use", ["PAPER", "MICRO_LIVE", "LIVE"])
def test_non_shadow_without_record_is_blocked(use):
    row = o3.measure_oracle_lag_observation(actionable_obs(), NOW, use=use)
    assert row["actionable"] is False and row["decision"] == "BLOCKED_TOS_RECORD" and row["reason_code"] == "TOS_RECORD_MISSING"


def test_valid_record_unblocks_paper():
    ob = actionable_obs()
    row = o3.measure_oracle_lag_observation(ob, NOW, use="PAPER", terms_records={ob.protocol: record(ob.protocol)})
    assert row["actionable"] is True and row["tos_gate"]["reason"] == "TOS_RECORD_VALID"


@pytest.mark.parametrize("over,reason", [
    ({"oracle_latency_execution_permitted": False}, "TOS_PROHIBITS_LATENCY_EXECUTION"),
    ({"expiry_date": "2026-11-28"}, "TOS_RECORD_EXPIRED"),
    ({"reviewed_date": "2026-12-01"}, "TOS_RECORD_NOT_YET_VALID"),
    ({"terms_sha256": "xyz"}, "TOS_RECORD_INVALID"),
    ({"terms_url": "http://example.org/terms"}, "TOS_RECORD_INVALID"),
    ({"reviewed_by": " "}, "TOS_RECORD_INVALID"),
    ({"reviewed_date": "2026/11/01"}, "TOS_RECORD_INVALID"),
    ({"oracle_latency_execution_permitted": "yes"}, "TOS_RECORD_INVALID"),
    ({"unexpected": 1}, "TOS_RECORD_INVALID"),
    ({"protocol": "someone_else"}, "TOS_RECORD_INVALID"),
])
def test_bad_records_fail_closed(over, reason):
    ob = actionable_obs()
    row = o3.measure_oracle_lag_observation(ob, NOW, use="LIVE", terms_records={ob.protocol: record(ob.protocol, **over)})
    assert row["actionable"] is False and row["reason_code"] == reason


def test_snapshot_passes_use_and_records_through_and_still_verifies():
    obs = FRAME["observations"]
    blocked = o3.evaluate_o3_oracle_lag_snapshot(obs, NOW, use="PAPER")
    assert blocked["summary"]["actionable_count"] == 0 and o3.verify_o3_oracle_lag_snapshot(blocked)
    records = {ob.protocol: record(ob.protocol) for ob in obs}
    allowed = o3.evaluate_o3_oracle_lag_snapshot(obs, NOW, use="PAPER", terms_records=records)
    shadow = o3.evaluate_o3_oracle_lag_snapshot(obs, NOW)
    assert allowed["summary"]["actionable_count"] == shadow["summary"]["actionable_count"] > 0


def test_oev_routes_are_only_confirmed_ones():
    assert o3.PROTOCOL_OEV_ROUTES == {"aave_v3": "CHAINLINK_SVR"}
    assert set(o3.OEV_AUCTIONS) == {"REDSTONE_ATOM", "CHAINLINK_SVR", "API3_OEV"}
    with pytest.raises(o3.O3OracleLagValidationError):
        o3.protocol_terms_gate("aave_v3", "YOLO", NOW)


def test_typed_record_accepted():
    rec = o3.ProtocolTermsRecord(**record("aave_v3"))
    assert o3.protocol_terms_gate("aave_v3", "LIVE", NOW, {"aave_v3": rec})["allowed"] is True
