"""Wave 62: every scanned strategy-folder module has a curated catalog row with a class.

The estate counts (total modules, active strategies, helpers, retired) used to be pinned as literals in a dozen
tests and moved every time a recorder, shadow log or feed bridge landed under a scanned desk folder, because the
AST heuristic promoted any uncatalogued module with functions to an active strategy. The counts are now derived
from the curated catalog (``catalog_derived_counts``) and this file fails with "add a catalog row for apex/..."
the moment a module appears without one. Pure Lane A, offline, AST only.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex import universal_strategy_infra_adapter as USIA

ROOT = Path(__file__).resolve().parents[1]

# Wave 61 infrastructure that the heuristic had promoted to active strategies (73 -> 82). Each one records,
# converts, labels or replays evidence for a strategy that already has its own row.
WAVE61_INFRASTRUCTURE = {
    "liq_desk/o1_liquidation_shadow_log": "SHADOW_LOG",
    "liq_desk/o2_liq_map_adapter": "FEED_ADAPTER",
    "liq_desk/o3_oracle_lag_recorder": "DATA_RECORDER",
    "liq_desk/o4_alert_writer": "RISK_ALERT_WRITER",
    "meme_desk/feed_frame_bridge": "FEED_BRIDGE",
    "meme_desk/listing_recorder": "DATA_RECORDER",
    "meme_desk/shield_outcomes": "OUTCOME_LABELLER",
    "meme_desk/wash_bundler_tape": "FEATURE_EXTRACTOR",
    "rates/r1_supplement_feeds": "DATA_RECORDER",
    "rates/r2_paper_book": "REPLAY_HARNESS",
    "sessions/s3_selection": "STUDY_RUNNER",
}


def test_every_scanned_module_has_a_catalog_row():
    missing = USIA.uncatalogued_strategy_modules(ROOT)
    orphans = USIA.orphan_catalog_rows(ROOT)
    assert missing == () and orphans == (), USIA.catalog_gap_message(missing, orphans)


def test_registry_counts_equal_the_catalog_derived_counts():
    pins = USIA.catalog_derived_counts(ROOT)
    entries = USIA.build_universal_strategy_registry(ROOT)
    assert all(e["catalog_source"] == "CURATED" for e in entries)
    summary = USIA.summarize_registry(entries)
    assert summary["total_modules"] == pins["total_modules"] == len(entries)
    assert summary["active_strategy_count"] == pins["active_strategy_count"]
    assert summary["helper_only_count"] == pins["helper_only_count"]
    assert summary["retired_permanently_count"] == pins["retired_permanently_count"]
    assert pins["total_modules"] == (
        pins["active_strategy_count"] + pins["helper_only_count"] + pins["retired_permanently_count"]
    )
    active_ids = {e["strategy_id"] for e in entries if e["is_active_strategy"]}
    assert active_ids == set(pins["active_strategy_ids"])
    # Every active strategy has an explicit (not inferred) live-rail binding, and nothing else does.
    assert active_ids == set(USIA.CURATED_STRATEGY_LIVE_RAIL_MAP)


def test_wave61_infrastructure_modules_are_helpers_not_strategies():
    entries = {e["strategy_id"]: e for e in USIA.build_universal_strategy_registry(ROOT)}
    for key, role in WAVE61_INFRASTRUCTURE.items():
        row = USIA.CURATED_CATALOG[key]
        assert row.status == USIA.STATUS_HELPER, key
        assert row.helper_role == role, key
        entry = entries[key.replace("/", ".")]
        assert entry["is_active_strategy"] is False, key
        assert entry["live_rail_status"] == USIA.LIVE_RAIL_STATUS_HELPER_ONLY, key
        assert entry["target_live_rail_id"] is None, key
        assert key.replace("/", ".") not in USIA.CURATED_STRATEGY_LIVE_RAIL_MAP, key


@pytest.mark.parametrize(
    "rel_key",
    [
        "liq_desk/o9_liquidation_shadow_log",
        "liq_desk/o9_alert_writer",
        "meme_desk/relay_feed_bridge",
        "meme_desk/x_feed",
        "rates/r9_supplement_feeds",
        "liq_desk/o9_map_adapter",
        "meme_desk/h9_replay",
        "strategies/readiness_doctor",
        "strategies/fleet_status",
        "ground_truth/g9_public_recorders",
        "meme_desk/shield_outcomes",
    ],
)
def test_heuristic_never_promotes_infrastructure_stems(rel_key: str):
    facts = USIA.ModuleFacts(
        rel_key=rel_key,
        module_path=f"apex/{rel_key}.py",
        parse_ok=True,
        line_count=400,
        top_level_defs=25,
        declares_paper_shadow_only=True,
        declares_live_order_capable_false=True,
        native_hooks=(),
        source_fingerprint="0" * 16,
        doc_first_sentence="Records public data for a desk.",
    )
    assert USIA._heuristic_spec(rel_key, facts).status == USIA.STATUS_HELPER


def test_heuristic_still_classifies_an_uncatalogued_signal_module_as_a_strategy():
    facts = USIA.ModuleFacts(
        rel_key="strategies/new_funding_signal",
        module_path="apex/strategies/new_funding_signal.py",
        parse_ok=True,
        line_count=400,
        top_level_defs=25,
        declares_paper_shadow_only=True,
        declares_live_order_capable_false=True,
        native_hooks=(),
        source_fingerprint="0" * 16,
        doc_first_sentence="Trades the funding spread.",
    )
    assert USIA._heuristic_spec("strategies/new_funding_signal", facts).status == USIA._AUTO


def test_catalog_derived_counts_fail_closed_naming_the_row_to_add(tmp_path: Path):
    desk = tmp_path / "apex" / "liq_desk"
    desk.mkdir(parents=True)
    (desk / "__init__.py").write_text("", encoding="utf-8")
    (desk / "brand_new_module.py").write_text('"""New module."""\n\ndef f():\n    return 1\n', encoding="utf-8")
    assert USIA.uncatalogued_strategy_modules(tmp_path) == ("liq_desk/brand_new_module",)
    with pytest.raises(USIA.UniversalAdapterError) as err:
        USIA.catalog_derived_counts(tmp_path)
    assert err.value.code == "UNCATALOGUED_STRATEGY_MODULE"
    assert "add a catalog row for apex/liq_desk/brand_new_module.py" in str(err.value)
    # Every curated row is an orphan in this empty estate, and the message says to remove it.
    assert "remove the catalog row for apex/carry_exec/engine.py" in str(err.value)
