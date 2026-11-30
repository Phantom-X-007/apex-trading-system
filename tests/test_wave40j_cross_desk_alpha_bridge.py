"""Wave 40-J: Unified Cross-Desk Alpha Fusion & Signal-to-Execution Action Queue. Offline, deterministic, no network, no host paths.

Covers: the five global vetoes (O4, O2/C11, H1/H2, Drift + MT5 guard, simulated-fixture quarantine) each with a positive control, exact
Decimal Center Book netting, the R1 financing overlay and C09/stress gates, coupling / C10 / regime sizing, three-tier routing, causal
``prefix_sha256`` invariance with a leaky negative control, NaN/Inf/float fail-closed handling, viewer safety and edition scoping, SHA-256
tamper rejection, loader behaviour on sealed fixture files, producer-shape compatibility, and a smoke test on the real ``state/`` dir.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import random
import re
import time
from decimal import Decimal
from pathlib import Path

import pytest

from apex import cross_desk_alpha_bridge as b

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "cross_desk_alpha_bridge.py"
NOW = 1_796_045_585_473
D = Decimal


def cand(**kw):
    base = dict(symbol="BTC", venue="hyperliquid", desk_id="desk", source_engine="V10", direction="LONG", raw_edge_bp="30",
                est_cost_bp="10", confidence_0_1="0.8", capital_required_usd="100000", data_origin="live_public",
                provenance_verified=True, ts_ms=NOW - 1000)
    base.update(kw)
    return base


def atomic(**kw):
    base = dict(symbol="USDE", venue="arbitrum", desk_id="atomic", source_engine="FL01_MULTI_DEX_ATOMIC_ARB", direction="ATOMIC_FLASH",
                capital_required_usd="0", notional_usd="500000")
    base.update(kw)
    return cand(**base)


def fuse(cs, ctx=None, cfg=None, as_of=NOW):
    return b.fuse_candidates(cs, as_of_ms=as_of, context=ctx, config=cfg)


def ids(queue):
    return [e["candidate_id"] for e in queue]


def reasons(out):
    return {r["candidate_id"]: r["reason_codes"] for r in out["rejected"]}


def rehash(doc):
    doc["prefix_sha256"] = b.decision_sha256(doc)
    doc["causality"]["prefix_sha256"] = doc["prefix_sha256"]
    doc["snapshot_sha256"] = b.compute_snapshot_sha256(doc)
    return doc


def no_floats(raw: str) -> None:
    def hook(value):
        raise AssertionError(f"float on the wire: {value}")
    json.loads(raw, parse_float=hook, parse_constant=hook)


# ---------------------------------------------------------------------------
# Module hygiene
# ---------------------------------------------------------------------------
def test_constitutional_flags_schema_and_edition_scope():
    assert b.PAPER_SHADOW_ONLY is True and b.LIVE_ORDER_CAPABLE is False and b.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert b.SCHEMA == "apex.cross_desk_alpha_bridge.v1" and b.WAVE == "40-J"
    assert b.EDITION_SCOPE == "prime_and_intafaced_only"
    assert b.TIER_ORDER == ("TIER_1_ZERO_COLLATERAL_ATOMIC", "TIER_2_MARKET_NEUTRAL_CARRY_AND_MM", "TIER_3_DIRECTIONAL_STRUCTURAL_ALPHA")


def test_module_has_no_live_imports_no_network_no_writes_no_float_calls():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    banned = {"subprocess", "socket", "requests", "urllib", "http", "ccxt", "websocket", "websockets", "asyncio", "numpy", "pandas"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex"), node.module  # stdlib only: no engine, no apex.live
            assert (node.module or "").split(".")[0] not in banned, node.module
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("apex") and a.name.split(".")[0] not in banned for a in node.names)
        if isinstance(node, ast.Call):
            fn = node.func
            assert not (isinstance(fn, ast.Name) and fn.id in {"float", "exec", "eval", "open"})
            assert not (isinstance(fn, ast.Attribute) and fn.attr in {"write_text", "write_bytes", "unlink", "rename", "replace",
                                                                      "mkdir", "touch", "rmdir", "chmod"})


def test_module_never_names_protected_or_secret_paths():
    src = MODULE_PATH.read_text(encoding="utf-8")
    for needle in ("oms_switches", "state/mainnet", "HL_EDGE.md", "trials.py", "private_key", "api_secret", "ARMED"):
        assert needle not in src, needle
    assert re.search(r"\.env\b", src) is None  # a dotenv file (os.environ is fine and is not matched)


# ---------------------------------------------------------------------------
# Strict inputs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [True, None, 1.5, float("nan"), float("inf"), "NaN", "Infinity", "-Infinity", "abc", D("NaN"),
                                 D("Infinity"), "1e999999", [], {}])
def test_strict_decimal_refuses_bool_none_float_nan_inf_text_and_huge(bad):
    with pytest.raises(b.BridgeInputError):
        b._d(bad, "x")


def test_strict_decimal_accepts_int_str_decimal():
    assert b._d(5, "x") == 5 and b._d(" 1.25 ", "x") == D("1.25") and b._d(D("2.5"), "x") == D("2.5")


def test_candidate_happy_path_derives_net_edge_and_stable_id():
    c = b.normalize_candidate(cand())
    assert c.net_edge_bp == D(20) and c.underlying == "BTC" and c.engine_key == "V10"
    assert c.candidate_id == b.normalize_candidate(cand()).candidate_id
    assert c.candidate_id != b.normalize_candidate(cand(ts_ms=NOW - 999)).candidate_id
    assert b.normalize_candidate(cand(net_edge_bp="20")).net_edge_bp == D(20)


@pytest.mark.parametrize("patch,field", [
    ({"net_edge_bp": "21"}, "net_edge_bp"), ({"direction": "FLAT"}, "direction"), ({"data_origin": "mock"}, "data_origin"),
    ({"confidence_0_1": "1.01"}, "confidence_0_1"), ({"confidence_0_1": "-0.1"}, "confidence_0_1"),
    ({"est_cost_bp": "-1"}, "est_cost_bp"), ({"capital_required_usd": "-1"}, "capital_required_usd"),
    ({"ts_ms": True}, "ts_ms"), ({"ts_ms": -1}, "ts_ms"), ({"ts_ms": 1.5}, "ts_ms"), ({"provenance_verified": 1}, "provenance_verified"),
    ({"raw_edge_bp": 12.5}, "raw_edge_bp"), ({"symbol": "http://evil/x"}, "symbol"),
    ({"symbol": "0x" + "ab" * 20}, "symbol"), ({"venue": ""}, "venue"), ({"horizon_days": 0}, "horizon_days"),
    ({"financed": "yes"}, "financed"), ({"bogus": 1}, "unknown_field"),
])
def test_candidate_fail_closed_fields(patch, field):
    with pytest.raises(b.BridgeInputError) as ei:
        b.normalize_candidate(cand(**patch))
    assert ei.value.field == field


def test_candidate_missing_field_and_non_mapping_and_atomic_needs_principal():
    raw = cand()
    del raw["confidence_0_1"]
    with pytest.raises(b.BridgeInputError):
        b.normalize_candidate(raw)
    with pytest.raises(b.BridgeInputError):
        b.normalize_candidate(["not", "a", "mapping"])
    with pytest.raises(b.BridgeInputError):
        b.normalize_candidate(atomic(notional_usd="0"))


def test_nan_inf_float_candidates_are_rejected_not_raised_and_do_not_block_good_ones():
    bad = [cand(raw_edge_bp="NaN"), cand(raw_edge_bp="Infinity", desk_id="x"), cand(est_cost_bp=float("nan"), desk_id="y"),
           cand(confidence_0_1="nan", desk_id="z"), "garbage"]
    out = fuse(bad + [cand(desk_id="good")])
    assert len(ids(out["live_actionable_queue"])) == 1
    codes = [c for r in out["rejected"] for c in r["reason_codes"]]
    assert sum(c.startswith("INVALID_INPUT:") for c in codes) == 5
    assert all(not isinstance(v, float) for v in json.loads(json.dumps(out)).values() if not isinstance(v, (dict, list)))


def test_bad_context_and_config_raise_fail_closed():
    for ctx in ({"o4": {"BTC": {"active": "yes"}}}, {"h1_wash": {"BTC": "NaN"}}, {"h2_bundler": {"BTC": "101"}},
                {"box_stress_multiplier": "1.5"}, {"nope": 1}, {"regime": {"size_multiplier": "NaN"}}, {"posture": {"new_risk_entries_blocked": 1}}):
        with pytest.raises(b.BridgeInputError):
            fuse([cand()], ctx)
    for cfg in ({"max_age_ms": 0}, {"max_age_ms": 1.5}, {"min_net_edge_bp": "-1"}, {"nope": 1}, {"default_prior_confidence": "2"}):
        with pytest.raises(b.BridgeInputError):
            fuse([cand()], cfg=cfg)


# ---------------------------------------------------------------------------
# Staleness, duplicates and the edge gate
# ---------------------------------------------------------------------------
def test_staleness_boundary_is_exact():
    age = b.BridgeConfig().max_age_ms
    assert len(fuse([cand(ts_ms=NOW - age)])["live_actionable_queue"]) == 1
    out = fuse([cand(ts_ms=NOW - age - 1)])
    assert out["live_actionable_queue"] == [] and list(reasons(out).values()) == [[b.R_STALE]]
    assert len(fuse([cand(ts_ms=NOW - 5_000)], cfg={"max_age_ms": 5000})["live_actionable_queue"]) == 1


def test_duplicate_candidate_id_keeps_first_only():
    out = fuse([cand(candidate_id="dup", raw_edge_bp="40"), cand(candidate_id="dup", raw_edge_bp="50", ts_ms=NOW - 500)])
    assert ids(out["live_actionable_queue"]) == ["dup"] and out["live_actionable_queue"][0]["raw_edge_bp"] == "40"
    assert b.R_DUP in reasons(out)["dup"]


@pytest.mark.parametrize("raw,cost,ok", [("10", "10", False), ("10.000001", "10", True), ("5", "10", False)])
def test_net_edge_must_be_strictly_positive(raw, cost, ok):
    out = fuse([cand(raw_edge_bp=raw, est_cost_bp=cost)])
    assert bool(out["live_actionable_queue"]) is ok
    if not ok:
        assert b.R_EDGE in list(reasons(out).values())[0]


def test_min_net_edge_config_raises_the_bar():
    assert fuse([cand()], cfg={"min_net_edge_bp": "20"})["live_actionable_queue"] == []
    assert len(fuse([cand()], cfg={"min_net_edge_bp": "19.999999"})["live_actionable_queue"]) == 1


# ---------------------------------------------------------------------------
# Veto 1: Drift hard-block and MT5 demo-only guard
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("patch", [{"venue": "drift"}, {"venue": "Drift Protocol"}, {"venue": "solana", "route": ["raydium", "drift_perps"]},
                                   {"symbol": "DRIFT-PERP"}])
def test_drift_is_hard_blocked_everywhere(patch):
    out = fuse([cand(**patch)])
    assert out["live_actionable_queue"] == [] and out["shadow_model_queue"] == []
    assert b.R_DRIFT in list(reasons(out).values())[0]


def test_drift_block_survives_every_attempt_to_relax_it():
    for kwargs in ({"ctx": {"venue_guards": {"hard_blocked": [], "demo_only": []}}}, {"cfg": {"min_net_edge_bp": "0"}}):
        out = fuse([cand(venue="drift", data_origin="offline_sample", provenance_verified=False)], **kwargs)
        assert out["live_actionable_queue"] == [] and out["shadow_model_queue"] == []  # not even the shadow queue


def test_mt5_is_demo_only_and_never_live():
    out = fuse([cand(venue="icmarkets_mt5"), cand(venue="IC Markets MT5", desk_id="b")])
    assert out["live_actionable_queue"] == [] and len(out["shadow_model_queue"]) == 2
    for e in out["shadow_model_queue"]:
        assert e["execution_state"] == "DEMO_ONLY" and b.S_MT5 in e["shadow_reasons"] and e["order_capable"] is False


def test_extra_guard_venues_from_context_only_tighten():
    out = fuse([cand(venue="newvenue"), cand(venue="hyperliquid", desk_id="b")], {"venue_guards": {"hard_blocked": ["newvenue"]}})
    assert [e["venue"] for e in out["live_actionable_queue"]] == ["hyperliquid"]
    out = fuse([cand(venue="demoex")], {"venue_guards": {"demo_only": ["demoex"]}})
    assert out["live_actionable_queue"] == [] and out["shadow_model_queue"][0]["execution_state"] == "DEMO_ONLY"


# ---------------------------------------------------------------------------
# Veto 2: simulated-fixture quarantine
# ---------------------------------------------------------------------------
def test_offline_sample_is_quarantined_to_shadow_queue():
    out = fuse([cand(data_origin="offline_sample"), cand(desk_id="live")])
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["live"]
    shadow = out["shadow_model_queue"][0]
    assert shadow["shadow_reasons"] == [b.S_FIXTURE] and shadow["evidence_class"] == "SIMULATED_FIXTURE" and shadow["queue"] == "SHADOW_MODEL"


def test_unverified_provenance_is_also_shadow_only():
    out = fuse([cand(provenance_verified=False, data_origin="live_public")])
    assert out["live_actionable_queue"] == [] and out["shadow_model_queue"][0]["shadow_reasons"] == [b.S_UNVERIFIED]


def test_property_no_fixture_or_unverified_row_ever_reaches_live_queue():
    rng = random.Random(40_010)
    for _ in range(25):
        cs = [cand(desk_id=f"d{i}", symbol=rng.choice(["BTC", "ETH", "SOL"]), direction=rng.choice(["LONG", "SHORT"]),
                   data_origin=rng.choice(b.DATA_ORIGINS), provenance_verified=rng.random() > 0.3,
                   venue=rng.choice(["hyperliquid", "binance", "icmarkets_mt5", "drift"]), raw_edge_bp=str(rng.randint(5, 60)),
                   ts_ms=NOW - rng.randint(0, 4_000_000)) for i in range(12)]
        out = fuse(cs)
        for e in out["live_actionable_queue"]:
            assert e["data_origin"] != "offline_sample" and e["provenance_verified"] is True and e["venue"] not in ("drift", "icmarkets_mt5")
            assert e["shadow_reasons"] == [] and e["execution_state"] == "PAPER_SHADOW_ONLY"
        assert all(e["venue"] != "drift" for e in out["shadow_model_queue"])


def test_research_verdict_gate_routes_failed_engine_to_shadow_only():
    ctx = {"research_verdicts": {"F01": {"status": "FAILS_PRE_REGISTERED_BAR", "passes": False}, "F03": {"status": "PASSES_DEV_BAR_FORWARD_ONLY", "passes": True}}}
    out = fuse([cand(source_engine="F01", direction="NEUTRAL_ARB", desk_id="a"), cand(source_engine="F03", direction="NEUTRAL_ARB", desk_id="b"),
                cand(source_engine="F05", direction="NEUTRAL_ARB", desk_id="c")], ctx)
    assert sorted(e["desk_id"] for e in out["live_actionable_queue"]) == ["b", "c"]  # no verdict -> no gate
    assert out["shadow_model_queue"][0]["shadow_reasons"] == [b.S_RESEARCH]


# ---------------------------------------------------------------------------
# Veto 3: O4 manipulation radar
# ---------------------------------------------------------------------------
O4_UP = {"o4": {"PUMP": {"active": True, "push_direction": "LONG"}}}


def test_o4_blocks_chasing_the_push_but_allows_fading_it():
    out = fuse([cand(symbol="PUMP", desk_id="chase", direction="LONG"), cand(symbol="PUMP", desk_id="fade", direction="SHORT", source_engine="O4")], O4_UP)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["fade"]
    assert b.R_O4_CHASE in list(reasons(out).values())[0]
    down = {"o4": {"PUMP": {"active": True, "push_direction": "SHORT"}}}
    assert [e["desk_id"] for e in fuse([cand(symbol="PUMP", direction="LONG")], down)["live_actionable_queue"]] == ["desk"]


def test_o4_positive_controls_other_symbols_inactive_and_non_chasing_directions():
    cs = [cand(symbol="OTHER"), cand(symbol="PUMP", direction="NEUTRAL_ARB", source_engine="H5", desk_id="n"),
          atomic(symbol="PUMP", desk_id="a")]
    assert len(fuse(cs, O4_UP)["live_actionable_queue"]) == 3
    assert len(fuse([cand(symbol="PUMP")], {"o4": {"PUMP": {"active": False, "push_direction": "LONG"}}})["live_actionable_queue"]) == 1


def test_o4_self_defence_blocks_all_new_entries_in_the_attacked_market():
    ctx = {"o4": {"PUMP": {"active": True, "block_new_entries": True}}}
    cs = [cand(symbol="PUMP", direction=d, source_engine=e, desk_id=d) for d, e in (("LONG", "V10"), ("SHORT", "SP02"), ("NEUTRAL_ARB", "H5"))]
    out = fuse(cs + [atomic(symbol="PUMP", desk_id="atomic")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["atomic"]  # an atomic route holds no HL size
    assert all(r == [b.R_O4_DEFENCE] for r in reasons(out).values())


def test_o4_active_with_unknown_direction_fails_closed_for_directional_only():
    ctx = {"o4": {"PUMP": {"active": True}}}
    out = fuse([cand(symbol="PUMP", direction="LONG", desk_id="l"), cand(symbol="PUMP", direction="SHORT", desk_id="s"),
                cand(symbol="PUMP", direction="NEUTRAL_ARB", source_engine="H5", desk_id="n")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["n"]
    assert set(sum(reasons(out).values(), [])) == {b.R_O4_UNKNOWN}


# ---------------------------------------------------------------------------
# Veto 4: O2 liquidation-cascade (Coupling C11)
# ---------------------------------------------------------------------------
def test_o2_blocks_fading_the_cascade_and_allows_following_it():
    ctx = {"o2": {"SOL": {"active": True, "blocked_fade_side": "LONG"}}}
    out = fuse([cand(symbol="SOL", direction="LONG", desk_id="fade"), cand(symbol="SOL", direction="SHORT", source_engine="O2", desk_id="follow")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["follow"]
    assert list(reasons(out).values()) == [[b.R_O2]]


def test_o2_cascade_direction_is_equivalent_to_the_opposite_blocked_side():
    ctx = {"o2": {"SOL": {"active": True, "cascade_direction": "SHORT"}}}
    out = fuse([cand(symbol="SOL", direction="LONG", desk_id="l"), cand(symbol="SOL", direction="SHORT", desk_id="s")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["s"]


def test_o2_without_a_side_blocks_only_flagged_fades():
    ctx = {"o2": {"SOL": {"active": True}}}
    out = fuse([cand(symbol="SOL", direction="LONG", is_fade=True, desk_id="f"), cand(symbol="SOL", direction="LONG", desk_id="t")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["t"]
    assert len(fuse([cand(symbol="SOL", is_fade=True)], {"o2": {"SOL": {"active": False}}})["live_actionable_queue"]) == 1
    assert len(fuse([cand(symbol="ETH", is_fade=True)], ctx)["live_actionable_queue"]) == 1


# ---------------------------------------------------------------------------
# Veto 5: H1 wash volume and H2 bundler overhang (C08 / C14 / meme shield)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ctx,score,blocked,code", [
    ("h1_wash", "59.99", False, b.R_H1), ("h1_wash", "60", True, b.R_H1), ("h1_wash", "100", True, b.R_H1),
    ("h2_bundler", "25", False, b.R_H2), ("h2_bundler", "25.000001", True, b.R_H2), ("h2_bundler", "80", True, b.R_H2)])
def test_h1_h2_thresholds_block_long_entries_exactly(ctx, score, blocked, code):
    out = fuse([cand(symbol="MEME")], {ctx: {"MEME": score}})
    assert (out["live_actionable_queue"] == []) is blocked
    if blocked:
        assert list(reasons(out).values()) == [[code]]


def test_h1_h2_never_block_short_the_fake_or_neutral_or_other_symbols():
    ctx = {"h1_wash": {"MEME": "95"}, "h2_bundler": {"MEME": "70"}}
    cs = [cand(symbol="MEME", direction="SHORT", source_engine="H1", desk_id="short"), cand(symbol="CLEAN", desk_id="clean"),
          cand(symbol="MEME", direction="NEUTRAL_ARB", source_engine="H5", desk_id="neutral")]
    assert sorted(e["desk_id"] for e in fuse(cs, ctx)["live_actionable_queue"]) == ["clean", "neutral", "short"]


@pytest.mark.parametrize("key,code", [("meme_shield_deny", b.R_SHIELD), ("blacklist", b.R_C08), ("c14_exit", b.R_C14)])
def test_shield_blacklist_and_collapse_block_new_longs_only(key, code):
    out = fuse([cand(symbol="xyz:BAD", desk_id="long"), cand(symbol="BAD", direction="SHORT", desk_id="short")], {key: ["BAD"]})
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["short"]
    assert list(reasons(out).values()) == [[code]]


def test_c04_twap_fade_veto_blocks_flagged_fades_only():
    ctx = {"fade_veto": {"NVDA": "C04_TWAP_FADE_VETO"}}
    out = fuse([cand(symbol="xyz:NVDA", is_fade=True, desk_id="fade"), cand(symbol="xyz:NVDA", desk_id="trend")], ctx)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["trend"]


def test_all_vetoes_are_collected_for_the_audit_trail_not_short_circuited():
    ctx = {"h1_wash": {"MEME": "90"}, "blacklist": ["MEME"], "o4": {"MEME": {"active": True, "push_direction": "LONG"}}}
    out = fuse([cand(symbol="MEME", venue="drift")], ctx)
    assert set(list(reasons(out).values())[0]) == {b.R_DRIFT, b.R_O4_CHASE, b.R_H1, b.R_C08}


def test_veto_pipeline_is_declared_in_order_and_vetoes_precede_ranking():
    out = fuse([cand()])
    assert [v["id"] for v in out["vetoes_pipeline"]] == ["DRIFT", "O4", "O2_C11", "H1_H2", "POSTURE", "R1_C09_C04", "QUARANTINE"]
    assert [v["order"] for v in out["vetoes_pipeline"]] == list(range(1, 8))


# ---------------------------------------------------------------------------
# Global posture, R1 overlay and C09 / stress gates
# ---------------------------------------------------------------------------
def test_global_posture_blocks_capital_using_candidates_but_not_zero_collateral_atomic():
    ctx = {"posture": {"new_risk_entries_blocked": True, "defcon": "DEFCON_1_EMERGENCY"}}
    out = fuse([cand(desk_id="cap"), cand(desk_id="neutral", direction="NEUTRAL_ARB", source_engine="H5"), atomic()], ctx)
    assert [e["tier"] for e in out["live_actionable_queue"]] == [1]
    assert all(r == [b.R_POSTURE] for r in reasons(out).values())


R1_OK = {"rates": {"cheapest_borrow_apr_pct": "0.5696", "allow_new_borrowing": True, "carry_spread_pct": "9.7804", "regime": "NORMAL"}}


def test_r1_overlay_saving_is_exact_and_changes_the_net_edge():
    c = cand(source_engine="H5", direction="NEUTRAL_ARB", financed=True, financing_apr_pct="8", horizon_days="30", raw_edge_bp="100", est_cost_bp="60")
    e = fuse([c], R1_OK)["live_actionable_queue"][0]
    saving = (D(8) - D("0.5696")) * 100 * 30 / 365
    assert D(e["r1_financing_saving_bp"]) == saving.quantize(D("0.000001")) and e["r1_note"] == "R1_CHEAPEST_FINANCING"
    assert D(e["net_edge_bp"]) == (D(40) + saving).quantize(D("0.000001"))
    assert e["est_cost_bp"] == "60"  # the overlay is reported separately, the input cost is never rewritten


def test_r1_overlay_rescues_a_marginal_edge_but_only_through_the_cheaper_financing():
    marginal = dict(source_engine="H5", direction="NEUTRAL_ARB", financed=True, financing_apr_pct="8", horizon_days="30", raw_edge_bp="60", est_cost_bp="60")
    assert fuse([cand(**marginal)])["live_actionable_queue"] == []                      # no rate map: nothing to overlay
    assert len(fuse([cand(**marginal)], R1_OK)["live_actionable_queue"]) == 1            # cheapest borrow makes it strictly positive
    assert fuse([cand(**{**marginal, "financed": False})], R1_OK)["live_actionable_queue"] == []  # not a financed sleeve: no overlay


@pytest.mark.parametrize("patch,note", [({"financing_apr_pct": "0.2"}, "R1_ALREADY_CHEAPEST"), ({"financing_apr_pct": None}, "R1_BASELINE_FINANCING_MISSING")])
def test_r1_overlay_notes_when_nothing_to_apply(patch, note):
    raw = cand(source_engine="H5", direction="NEUTRAL_ARB", financed=True, financing_apr_pct="8")
    raw.update(patch)
    if raw["financing_apr_pct"] is None:
        del raw["financing_apr_pct"]
    e = fuse([raw], R1_OK)["live_actionable_queue"][0]
    assert e["r1_note"] == note and e["r1_financing_saving_bp"] == "0"


def test_r1_stress_gate_and_c09_floor_block_financed_sleeves_only():
    fin = dict(source_engine="H5", direction="NEUTRAL_ARB", financed=True, financing_apr_pct="8")
    crisis = {"rates": {"cheapest_borrow_apr_pct": "0.5", "allow_new_borrowing": False, "carry_spread_pct": "9", "regime": "CRISIS"}}
    out = fuse([cand(**fin), cand(source_engine="H5", direction="NEUTRAL_ARB", desk_id="own")], crisis)
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["own"] and list(reasons(out).values()) == [[b.R_R1_STRESS]]
    thin = {"rates": {"cheapest_borrow_apr_pct": "0.5", "allow_new_borrowing": True, "carry_spread_pct": "1.99", "regime": "NORMAL"}}
    assert list(reasons(fuse([cand(**fin)], thin)).values()) == [[b.R_C09]]
    at_floor = {"rates": {"cheapest_borrow_apr_pct": "0.5", "allow_new_borrowing": True, "carry_spread_pct": "2", "regime": "NORMAL"}}
    assert len(fuse([cand(**fin)], at_floor)["live_actionable_queue"]) == 1


# ---------------------------------------------------------------------------
# Tier routing
# ---------------------------------------------------------------------------
T1 = ["FL01", "FL02", "FL03", "FL04", "FL05", "H14", "O1"]
T2 = ["H3", "H5", "H6", "H7", "H8", "R1", "R2", "R3", "F01", "F03", "F05"]
T3 = ["V10", "SP02", "SP06", "H1", "H2", "H9", "H10", "H11", "H12", "buy_the_breakers", "O2", "roc_reset"]


@pytest.mark.parametrize("engine,tier,direction", [(e, b.TIER_1, "ATOMIC_FLASH") for e in T1] + [(e, b.TIER_2, "NEUTRAL_ARB") for e in T2]
                         + [(e, b.TIER_3, "LONG") for e in T3])
def test_engine_to_tier_table_matches_the_owner_rollout_order(engine, tier, direction):
    extra = dict(capital_required_usd="0", notional_usd="100000") if direction == "ATOMIC_FLASH" else {}
    assert b.tier_of(b.normalize_candidate(cand(source_engine=engine, direction=direction, **extra))) == tier


def test_engine_ids_match_on_their_leading_token_and_unmapped_engines_fall_back_by_direction():
    assert b.engine_key("FL03_ONE_TX_COLLATERAL_ROTATION") == "FL03" and b.engine_key("SP02_KAUFMAN_ER") == "SP02" and b.engine_key("H10") == "H10"
    assert b.engine_key("buy_the_breakers") == "BUY_THE_BREAKERS" and b.engine_key("V10_L2_DEPTH") == "V10"
    fall = {d: b.tier_of(b.normalize_candidate(cand(source_engine="SOMETHING_NEW", direction=d, **(dict(capital_required_usd="0", notional_usd="9") if d == "ATOMIC_FLASH" else {}))))
            for d in b.DIRECTIONS}
    assert fall == {"LONG": b.TIER_3, "SHORT": b.TIER_3, "NEUTRAL_ARB": b.TIER_2, "ATOMIC_FLASH": b.TIER_1}


def test_tier_one_must_be_zero_collateral_and_atomic_and_vice_versa():
    out = fuse([atomic(capital_required_usd="1"), cand(source_engine="FL02", direction="LONG", desk_id="a"),
                cand(source_engine="H1", direction="ATOMIC_FLASH", capital_required_usd="0", notional_usd="5", desk_id="b")])
    codes = sorted(sum(reasons(out).values(), []))
    assert out["live_actionable_queue"] == [] and codes.count(b.R_T1_COLLATERAL) == 1 and codes.count(b.R_TIER_DIR) == 2


def test_global_rank_runs_tier_one_then_two_then_three_and_ranks_within_tiers_by_contribution():
    cs = [cand(desk_id="t3a", symbol="ETH", raw_edge_bp="50"), cand(desk_id="t3b", symbol="SOL", raw_edge_bp="90"),
          cand(desk_id="t2", source_engine="H5", direction="NEUTRAL_ARB", symbol="BTC"), atomic(desk_id="t1", raw_edge_bp="20")]
    q = fuse(cs)["live_actionable_queue"]
    assert [e["desk_id"] for e in q] == ["t1", "t2", "t3b", "t3a"] and [e["global_rank"] for e in q] == [1, 2, 3, 4]
    assert [e["rank_in_tier"] for e in q] == [1, 1, 1, 2] and [e["tier"] for e in q] == [1, 2, 3, 3]
    assert all(e["order_capable"] is False and e["requires_owner_approval"] is True and e["execution_state"] == "PAPER_SHADOW_ONLY" for e in q)
    tiers = fuse(cs)["tiers"]
    assert tiers[b.TIER_3]["live_actionable_ids"] == ids(q[2:]) and tiers[b.TIER_1]["live_actionable_ids"] == ids(q[:1])


def test_same_id_same_timestamp_candidates_resolve_identically_in_any_input_order():
    a = cand(candidate_id="same", raw_edge_bp="40", ts_ms=NOW - 10)
    c = cand(candidate_id="same", raw_edge_bp="90", ts_ms=NOW - 10)
    one, two = fuse([a, c]), fuse([c, a])
    assert b.decision_sha256(one) == b.decision_sha256(two) and len(one["live_actionable_queue"]) == 1
    assert b.R_DUP in reasons(one)["same"]


def test_arithmetic_is_exact_whatever_decimal_context_the_caller_runs_under():
    import decimal
    base_hash = b.decision_sha256(fuse([cand(raw_edge_bp="123.456789", est_cost_bp="0.000001"), cand(desk_id="s", direction="SHORT", raw_edge_bp="77.7")]))
    with decimal.localcontext() as ctx:
        ctx.prec = 4
        ctx.rounding = decimal.ROUND_DOWN
        c = b.normalize_candidate(cand(raw_edge_bp="123.456789", est_cost_bp="0.000001"))
        assert c.net_edge_bp == D("123.456788")                                       # a 4-digit caller context cannot round the exact net
        assert b.decision_sha256(fuse([cand(raw_edge_bp="123.456789", est_cost_bp="0.000001"), cand(desk_id="s", direction="SHORT", raw_edge_bp="77.7")])) == base_hash


def test_inputs_with_too_many_significant_digits_are_refused():
    assert b._d("1234567890.1234567890", "x") == D("1234567890.1234567890")           # 20 digits: accepted
    with pytest.raises(b.BridgeInputError):
        b._d("1234567890.12345678901", "x")                                            # 21 digits: refused, never silently rounded
    for bad in ("12.5", "-1", "1e3", True, "", "7" * 41, None, 1.5):
        with pytest.raises(b.BridgeInputError):
            b._units(bad, "u")
    assert b._units("5000000000000000000000", "u") == D("5000000000000000000000")


def test_ties_break_on_candidate_id_and_input_order_never_matters():
    same = [cand(candidate_id=f"id{i}", desk_id=f"d{i}", symbol=f"S{i}") for i in (3, 1, 2)]
    assert ids(fuse(same)["live_actionable_queue"]) == ["id1", "id2", "id3"]
    rng = random.Random(7)
    pool = [cand(desk_id=f"d{i}", symbol=rng.choice(["BTC", "ETH", "SOL"]), direction=rng.choice(["LONG", "SHORT"]),
                 raw_edge_bp=str(rng.randint(15, 80)), venue=rng.choice(["hyperliquid", "binance"]), ts_ms=NOW - rng.randint(0, 3000)) for i in range(20)]
    base = b.decision_sha256(fuse(pool))
    for _ in range(10):
        shuffled = pool[:]
        rng.shuffle(shuffled)
        assert b.decision_sha256(fuse(shuffled)) == base


# ---------------------------------------------------------------------------
# Center Book netting: exact Decimal math
# ---------------------------------------------------------------------------
def test_center_book_crosses_opposite_desks_with_exact_savings():
    out = fuse([cand(desk_id="A", direction="LONG", capital_required_usd="100000"),
                cand(desk_id="B", direction="SHORT", source_engine="SP02", capital_required_usd="40000")])
    (g,) = out["center_book"]["live_actionable"]
    assert g["underlying"] == "BTC" and g["desks"] == ["A", "B"] and g["conflicting_theses"] is True
    assert (g["gross_long_usd"], g["gross_short_usd"], g["crossed_notional_usd"], g["eliminated_gross_usd"]) == ("100000", "40000", "40000", "80000")
    assert g["avoided_cost_bp_per_side"] == "6.5" and g["avoided_cost_usd"] == "52"
    assert (g["net_external_exposure_usd"], g["net_external_side"]) == ("60000", "LONG")
    a, bb = out["live_actionable_queue"][1], out["live_actionable_queue"][0]
    if a["desk_id"] != "A":
        a, bb = bb, a
    assert (a["crossed_notional_usd"], a["residual_external_notional_usd"], a["crossing_saving_usd"]) == ("40000", "60000", "26")
    assert (bb["crossed_notional_usd"], bb["residual_external_notional_usd"], bb["crossing_saving_usd"]) == ("40000", "0", "26")
    # edge is earned on the residual only: 60000 * 20 bp * 0.8 + 26 saving for A; the flat leg earns just its saving
    assert D(a["expected_net_usd"]) == D(96) and D(a["contribution_usd"]) == D(122) and D(bb["expected_net_usd"]) == 0 and D(bb["contribution_usd"]) == D(26)


def test_center_book_odd_decimals_are_exact_and_conserved():
    out = fuse([cand(desk_id="A", capital_required_usd="33333.33"), cand(desk_id="B", direction="SHORT", capital_required_usd="11111.11")])
    (g,) = out["center_book"]["live_actionable"]
    assert g["crossed_notional_usd"] == "11111.11" and g["eliminated_gross_usd"] == "22222.22"
    assert D(g["avoided_cost_usd"]) == D("22222.22") * D("6.5") / D(10000)
    for e in out["live_actionable_queue"]:
        assert D(e["crossed_notional_usd"]) + D(e["residual_external_notional_usd"]) == D(e["effective_notional_usd"])


def test_center_book_fully_offsetting_desks_leave_no_external_order():
    out = fuse([cand(desk_id="A", capital_required_usd="50000"), cand(desk_id="B", direction="SHORT", capital_required_usd="50000")])
    (g,) = out["center_book"]["live_actionable"]
    assert g["net_external_exposure_usd"] == "0" and g["net_external_side"] == "FLAT"
    assert all(e["residual_external_notional_usd"] == "0" for e in out["live_actionable_queue"])


def test_center_book_pro_rata_allocation_across_several_desks():
    out = fuse([cand(desk_id="L1", capital_required_usd="60000"), cand(desk_id="L2", capital_required_usd="40000"),
                cand(desk_id="S1", direction="SHORT", capital_required_usd="50000")])
    by = {e["desk_id"]: e for e in out["live_actionable_queue"]}
    assert (by["L1"]["crossed_notional_usd"], by["L2"]["crossed_notional_usd"], by["S1"]["crossed_notional_usd"]) == ("30000", "20000", "50000")
    assert (by["L1"]["residual_external_notional_usd"], by["L2"]["residual_external_notional_usd"]) == ("30000", "20000")


def test_center_book_cross_venue_offset_is_reported_but_saves_nothing():
    out = fuse([cand(desk_id="A", venue="hyperliquid", capital_required_usd="50000"),
                cand(desk_id="B", venue="binance", direction="SHORT", capital_required_usd="50000")])
    (g,) = out["center_book"]["live_actionable"]
    assert g["crossed_notional_usd"] == "0" and g["avoided_cost_usd"] == "0" and g["cross_venue_offset_usd"] == "50000"
    assert g["net_external_exposure_usd"] == "0" and g["cross_venue_offset_saves_nothing"] is True
    assert all(e["residual_external_notional_usd"] == "50000" for e in out["live_actionable_queue"])  # two real external orders remain


def test_netting_never_rescues_a_rejected_candidate_and_never_crosses_the_quarantine_boundary():
    out = fuse([cand(desk_id="A"), cand(desk_id="B", direction="SHORT", raw_edge_bp="10", est_cost_bp="10")])
    assert [e["desk_id"] for e in out["live_actionable_queue"]] == ["A"] and out["center_book"]["live_actionable"] == []
    out = fuse([cand(desk_id="live", capital_required_usd="50000"),
                cand(desk_id="fixture", direction="SHORT", capital_required_usd="50000", data_origin="offline_sample")])
    assert out["center_book"] == {"live_actionable": [], "shadow_model": [], "assumptions": out["center_book"]["assumptions"]}
    assert out["live_actionable_queue"][0]["crossed_notional_usd"] == "0" and out["shadow_model_queue"][0]["crossed_notional_usd"] == "0"


def test_non_directional_candidates_are_never_netted():
    out = fuse([cand(desk_id="n", direction="NEUTRAL_ARB", source_engine="H5"), atomic(symbol="BTC")])
    assert out["center_book"]["live_actionable"] == [] and all(e["crossed_notional_usd"] == "0" for e in out["live_actionable_queue"])


def test_property_netting_conserves_notional_per_underlying_and_venue():
    rng = random.Random(40_011)
    for _ in range(30):
        cs = [cand(desk_id=f"d{i}", symbol=rng.choice(["BTC", "ETH"]), venue=rng.choice(["hyperliquid", "binance"]),
                   direction=rng.choice(["LONG", "SHORT"]), capital_required_usd=str(rng.randint(1, 10**6) / 100),
                   ts_ms=NOW - i) for i in range(10)]
        out = fuse(cs)
        cells = {}
        for e in out["live_actionable_queue"]:
            cell = cells.setdefault((e["underlying"], e["venue"]), {"LONG": [D(0), D(0), D(0)], "SHORT": [D(0), D(0), D(0)]})[e["direction"]]
            cell[0] += D(e["effective_notional_usd"]); cell[1] += D(e["crossed_notional_usd"]); cell[2] += D(e["residual_external_notional_usd"])
        for sides in cells.values():
            assert abs(sides["LONG"][1] - sides["SHORT"][1]) <= D("0.00001")                 # crossed legs match
            assert abs(sides["LONG"][1] - min(sides["LONG"][0], sides["SHORT"][0])) <= D("0.00001")
            assert abs((sides["LONG"][2] - sides["SHORT"][2]) - (sides["LONG"][0] - sides["SHORT"][0])) <= D("0.00001")  # net exposure kept


# ---------------------------------------------------------------------------
# Sizing: coupling boosts, C10 box stress, BOCPD / regime
# ---------------------------------------------------------------------------
def coupling(cid="C07_SHIELD_M1_M3_CONFLUENCE", symbol="BTC", direction="LONG", mult="2", origin="live_public"):
    return {"coupling_id": cid, "symbol": symbol, "direction": direction, "size_multiplier": mult, "input_origin": origin}


def test_coupling_boost_applies_only_above_one_from_live_or_local_evidence():
    def size(c, **kw):
        return D(fuse([cand(**kw)], {"couplings": [c]})["live_actionable_queue"][0]["size_multiplier"])
    assert size(coupling()) == 2
    assert size(coupling(mult="0.7")) == 1 and size(coupling(mult="1")) == 1                  # never a reduction, never a no-op boost
    assert size(coupling(origin="offline_sample")) == 1                                       # fixtures never boost
    assert size(coupling(direction="SHORT")) == 1 and size(coupling(symbol="ETH")) == 1       # same underlying and direction only
    e = fuse([cand()], {"couplings": [coupling(), coupling("C03_WHALE_X_ROC_RESET", mult="1.25")]})["live_actionable_queue"][0]
    assert e["size_multiplier"] == "2" and e["multiplier_components"]["coupling_boost_ids"] == ["C07_SHIELD_M1_M3_CONFLUENCE"]  # max, not product


def test_size_multiplier_is_capped_by_config():
    assert fuse([cand()], {"couplings": [coupling(mult="3")]})["live_actionable_queue"][0]["size_multiplier"] == "2"
    assert fuse([cand()], {"couplings": [coupling(mult="3")]}, {"max_size_multiplier": "1.5"})["live_actionable_queue"][0]["size_multiplier"] == "1.5"


def test_c10_and_regime_cuts_stack_but_spare_atomic_and_regime_spares_neutral():
    ctx = {"box_stress_multiplier": "0.2", "regime": {"size_multiplier": "0.5", "source": "bocpd", "state": "ELEVATED"}}
    q = {e["desk_id"]: e for e in fuse([cand(desk_id="long"), cand(desk_id="short", direction="SHORT", symbol="ETH"),
                                         cand(desk_id="neutral", direction="NEUTRAL_ARB", source_engine="H5", symbol="SOL"),
                                         atomic(desk_id="atomic")], ctx)["live_actionable_queue"]}
    assert D(q["long"]["size_multiplier"]) == D("0.1") and D(q["short"]["size_multiplier"]) == D("0.1")   # 0.2 x 0.5 on directional sleeves
    assert D(q["neutral"]["size_multiplier"]) == D("0.2")                                                 # BOCPD spares market-neutral
    assert D(q["atomic"]["size_multiplier"]) == 1                                                         # zero-collateral atomic arb preserved
    assert D(q["long"]["effective_notional_usd"]) == D("10000") and D(q["long"]["effective_capital_required_usd"]) == D("10000")


def test_c10_is_applied_once_and_combines_with_a_boost():
    ctx = {"box_stress_multiplier": "0.2", "couplings": [coupling(mult="1.5")]}
    assert D(fuse([cand()], ctx)["live_actionable_queue"][0]["size_multiplier"]) == D("0.3")


def test_merge_contexts_only_ever_tightens():
    a = {"posture": {"new_risk_entries_blocked": True}, "box_stress_multiplier": "0.2", "h1_wash": {"X": "70"},
         "rates": {"allow_new_borrowing": False}, "regime": {"size_multiplier": "0.4"}, "blacklist": ["A"]}
    c = {"posture": {"new_risk_entries_blocked": False}, "box_stress_multiplier": "0.9", "h1_wash": {"X": "10"},
         "rates": {"allow_new_borrowing": True}, "regime": {"size_multiplier": "0.8"}, "blacklist": ["B"]}
    m = b.merge_contexts(a, c)
    assert m["posture"]["new_risk_entries_blocked"] is True and m["box_stress_multiplier"] == D("0.2") and m["h1_wash"]["X"] == D(70)
    assert m["rates"]["allow_new_borrowing"] is False and m["regime"]["size_multiplier"] == D("0.4") and m["blacklist"] == ["A", "B"]
    assert b.merge_contexts(c, a) == m


# ---------------------------------------------------------------------------
# Causal prefix_sha256 proof
# ---------------------------------------------------------------------------
def future_set():
    rng = random.Random(40_012)
    return [cand(desk_id=f"d{i}", symbol=rng.choice(["BTC", "ETH", "SOL"]), direction=rng.choice(["LONG", "SHORT"]),
                 raw_edge_bp=str(rng.randint(15, 90)), ts_ms=NOW - 20_000 + i * 2_000) for i in range(14)]


def test_causal_proof_passes_with_future_rows_and_the_leaky_control_is_detected():
    cs = future_set()
    proof = b.prove_causal_prefix(cs, cutoff_ms=NOW - 20_000 + 6_500)
    assert proof["future_candidate_count"] > 0 and proof["visible_candidate_count"] > 0
    assert proof["prefix_sha256"] == proof["visible_only_sha256"] == proof["shuffled_future_sha256"] and proof["prefix_verified"] is True
    assert proof["leaky_original_sha256"] != proof["leaky_shuffled_sha256"] and proof["negative_control_detected"] is True
    assert proof["passed"] is True and proof["vacuous"] is False


def test_causal_proof_is_vacuous_without_future_rows_and_does_not_pass():
    cs = future_set()
    proof = b.prove_causal_prefix(cs, cutoff_ms=max(c["ts_ms"] for c in cs))
    assert proof["vacuous"] is True and proof["future_candidate_count"] == 0 and proof["passed"] is False


def test_causal_invariance_holds_at_every_cutoff_property():
    cs = future_set()
    stamps = sorted({c["ts_ms"] for c in cs})
    for cut in stamps[:-1]:
        proof = b.prove_causal_prefix(cs, cutoff_ms=cut, seed=cut % 1000)
        assert proof["passed"] is True, cut


def test_later_candidates_cannot_change_an_earlier_decision_directly():
    early, late = future_set()[:7], future_set()[7:]
    t = max(c["ts_ms"] for c in early)
    base = b.decision_sha256(fuse(early, as_of=t))
    assert b.decision_sha256(fuse(early + late, as_of=t)) == base
    poisoned = [{**c, "raw_edge_bp": "9999", "direction": "SHORT", "confidence_0_1": "1"} for c in late]
    assert b.decision_sha256(fuse(early + poisoned, as_of=t)) == base
    assert b.decision_sha256(b._leaky_fuse(early + poisoned, as_of_ms=t)) != base   # the harness really can see a leak


def test_future_stamped_malformed_rows_are_invisible_too():
    base = b.decision_sha256(fuse([cand()], as_of=NOW))
    junk = [cand(raw_edge_bp="NaN", ts_ms=NOW + 5), {"ts_ms": NOW + 9, "garbage": True}]
    assert b.decision_sha256(fuse([cand()] + junk, as_of=NOW)) == base


def test_visibility_boundary_is_inclusive():
    assert len(fuse([cand(ts_ms=NOW)], as_of=NOW)["live_actionable_queue"]) == 1
    assert fuse([cand(ts_ms=NOW + 1)], as_of=NOW)["summary"]["visible_candidates"] == 0


def test_fusion_is_deterministic_across_repeated_runs():
    cs = future_set()
    assert len({b.decision_sha256(fuse(cs, as_of=NOW)) for _ in range(5)}) == 1


# ---------------------------------------------------------------------------
# Snapshot: wire format, viewer safety, edition scope, tamper rejection
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def snap():
    cs = [cand(desk_id="A"), cand(desk_id="B", direction="SHORT", source_engine="SP02", capital_required_usd="40000"), atomic(),
          cand(desk_id="fx", data_origin="offline_sample", symbol="SOL"), cand(venue="drift", desk_id="dr"),
          cand(desk_id="mt5", venue="icmarkets_mt5", symbol="EURUSD")]
    return b.build_cross_desk_bridge_snapshot(candidates=cs, now_ms=NOW, load_state=False)


def test_snapshot_contract_and_flags(snap):
    assert snap["schema"] == b.SCHEMA and snap["wave"] == "40-J" and snap["generated_at_ms"] == NOW
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False and snap["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert snap["viewer_safe"] is True and snap["hard_lines_1_5_clean"] is True and snap["three_plane_isolated"] is True
    assert snap["summary"]["live_order_count"] == 0 and b.verify_cross_desk_bridge_snapshot(snap) is True
    assert snap["honesty"]["fixtures_in_live_queue"] is False and snap["honesty"]["vetoes_apply_whatever_their_origin"] is True
    assert snap["prefix_sha256"] == snap["causality"]["prefix_sha256"] == b.decision_sha256(snap)
    assert snap["summary"]["reason_counts"][b.R_DRIFT] == 1 and snap["summary"]["reason_counts"][b.S_FIXTURE] == 1


def test_edition_scope_keeps_the_internal_alpha_queue_out_of_apex_terminal(snap):
    assert snap["edition_scope"] == "prime_and_intafaced_only" and snap["terminal_edition_visible"] is False
    for edition in ("terminal", "all", "apex_terminal"):
        t = copy.deepcopy(snap)
        t["edition_scope"] = edition
        assert b.verify_cross_desk_bridge_snapshot(rehash(t)) is False
    t = copy.deepcopy(snap)
    t["terminal_edition_visible"] = True
    assert b.verify_cross_desk_bridge_snapshot(rehash(t)) is False


def test_zero_floats_exact_decimal_strings_and_json_roundtrip(snap):
    raw = json.dumps(snap)
    no_floats(raw)
    again = json.loads(raw)
    assert again == snap and b.verify_cross_desk_bridge_snapshot(again) is True
    for e in snap["live_actionable_queue"]:
        for key in ("raw_edge_bp", "net_edge_bp", "effective_notional_usd", "contribution_usd", "size_multiplier"):
            assert isinstance(e[key], str) and D(e[key]).is_finite()


def test_viewer_safety_no_urls_addresses_secrets_or_host_paths(snap):
    raw = json.dumps(snap)
    for needle in ("http://", "https://", "C:\\", "C:/", "/Users/", "/home/", "BEGIN PRIVATE KEY", "Bearer "):
        assert needle not in raw, needle
    assert re.search(r"\bsk-[A-Za-z0-9_-]{8,}", raw) is None and re.search(r"0x[0-9a-fA-F]{40}", raw) is None
    b._assert_viewer_safe(snap)
    for dirty in ({"x": "see https://example.com/a"}, {"x": "0x" + "ab" * 20}, {"x": "C:\\Users\\me\\key.txt"}, {"x": "/home/me/.ssh/id"},
                  {"x": "-----BEGIN RSA PRIVATE KEY-----"}, {"x": "Bearer abcdefghijklmnop"}):
        with pytest.raises(ValueError):
            b._assert_viewer_safe(dirty)
    with pytest.raises(TypeError):
        b.canonical_json({"x": 1.5})


def test_snapshot_is_deterministic_and_pins_its_clock():
    cs = [cand(desk_id="A"), atomic()]
    one = b.build_cross_desk_bridge_snapshot(candidates=cs, now_ms=NOW, load_state=False)
    assert one == b.build_cross_desk_bridge_snapshot(candidates=cs, now_ms=NOW, load_state=False)
    assert one["snapshot_sha256"] != b.build_cross_desk_bridge_snapshot(candidates=cs, now_ms=NOW + 1, load_state=False)["snapshot_sha256"]
    with pytest.raises(b.BridgeInputError):
        b.build_cross_desk_bridge_snapshot(now_ms=-1, load_state=False)
    with pytest.raises(b.BridgeInputError):
        b.build_cross_desk_bridge_snapshot(now_ms=True, load_state=False)


def test_tamper_rejection_raw_edits_break_the_seal(snap):
    def mutate(fn):
        t = copy.deepcopy(snap)
        fn(t)
        return t
    for fn in (lambda t: t["live_actionable_queue"][0].update(contribution_usd="999999"), lambda t: t.update(live_order_capable=True),
               lambda t: t.update(paper_shadow_only=False), lambda t: t.update(viewer_safe=False), lambda t: t["summary"].update(live_order_count=1),
               lambda t: t.pop("snapshot_sha256"), lambda t: t.update(snapshot_sha256="0" * 64), lambda t: t["rejected"].clear(),
               lambda t: t.update(prefix_sha256="0" * 64), lambda t: t.update(schema="apex.other.v1")):
        assert b.verify_cross_desk_bridge_snapshot(mutate(fn)) is False
    assert b.verify_cross_desk_bridge_snapshot(None) is False and b.verify_cross_desk_bridge_snapshot("x") is False
    assert b.verify_cross_desk_bridge_snapshot({}) is False and b.verify_cross_desk_bridge_snapshot([snap]) is False


def test_tamper_rejection_even_when_the_attacker_recomputes_every_hash(snap):
    fixture_entry = copy.deepcopy(snap["shadow_model_queue"][0])
    assert fixture_entry["data_origin"] == "offline_sample"
    forged = []

    t = copy.deepcopy(snap)                                        # a fixture smuggled into the live queue
    t["live_actionable_queue"].append({**fixture_entry, "queue": "LIVE_ACTIONABLE", "candidate_id": "forged"})
    forged.append(t)
    t = copy.deepcopy(snap)                                        # live queue entry relabelled as fixture-clean while still fixture
    t["live_actionable_queue"][0]["evidence_class"] = "SIMULATED_FIXTURE"
    forged.append(t)
    t = copy.deepcopy(snap)                                        # an order-capable plan entry
    t["live_actionable_queue"][0]["order_capable"] = True
    forged.append(t)
    t = copy.deepcopy(snap)                                        # approval requirement dropped
    t["live_actionable_queue"][0]["requires_owner_approval"] = False
    forged.append(t)
    t = copy.deepcopy(snap)                                        # a Drift entry in the shadow queue
    t["shadow_model_queue"][0]["venue"] = "drift"
    forged.append(t)
    t = copy.deepcopy(snap)                                        # an MT5 entry claiming to be live-capable
    mt5 = next(e for e in t["shadow_model_queue"] if e["venue"] == "icmarkets_mt5")
    mt5["execution_state"] = "PAPER_SHADOW_ONLY"
    forged.append(t)
    t = copy.deepcopy(snap)                                        # summary no longer matches the queue
    t["summary"]["live_actionable_count"] += 1
    forged.append(t)
    t = copy.deepcopy(snap)                                        # tier index disagrees with the queue
    t["tiers"][b.TIER_1]["live_actionable_ids"] = []
    forged.append(t)
    t = copy.deepcopy(snap)                                        # float smuggled onto the wire
    t["live_actionable_queue"][0]["net_edge_bp"] = 12.5
    forged.append(t)
    for t in forged:
        try:
            rehash(t)
        except (TypeError, ValueError):
            continue
        assert b.verify_cross_desk_bridge_snapshot(t) is False


# ---------------------------------------------------------------------------
# State loading: sealed fixture files in a temp directory
# ---------------------------------------------------------------------------
def seal(body):
    body = {k: v for k, v in body.items() if k != "snapshot_sha256"}
    return {**body, "snapshot_sha256": hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}


def put(d: Path, name, body, sealed=True):
    (d / name).write_text(json.dumps(seal(body) if sealed else body), encoding="utf-8")


def base(schema, **kw):
    return {"schema": schema, "paper_shadow_only": True, "live_order_capable": False, **kw}


def rate_map(allow=True, borrow="0.5696", carry="10.35", ts=NOW - 2000, **kw):
    return base("apex.usd_rate_map.v1", as_of_ms=ts, summary={
        "cheapest_borrow": {"effective_borrow_apr_pct": borrow, "ts_ms": ts, "venue": "deribit"},
        "highest_carry_or_lend": {"effective_lend_carry_apr_pct": carry, "instrument": "BTC-PERP", "ts_ms": ts, "venue": "hyperliquid"},
        "headline_net_spread_pct": str(D(carry) - D(borrow))},
        stress_gate={"allow_new_borrowing": allow, "regime": "NORMAL" if allow else "CRISIS"}, **kw)


def intel(blocked=False, fixtures=(), ts=NOW, upstreams=None):
    return base("apex.intel_summary.v1", now_ms=ts, defcon="DEFCON_5_NORMAL", metrics={"new_risk_entries_blocked": blocked},
                live_provenance={"simulated_fixture_feeds": list(fixtures)}, upstreams=upstreams or {})


def liq_desk(ts=NOW - 500):
    return base("apex.liq_desk.cascade_and_radar.v1", now_ms=ts,
                coupling_11_weekend_fade_veto={"coin": "SOL", "veto": True, "proposed_fade_side": "LONG"},
                o4_manipulation_radar=[{"token": "PUMP", "attack_detected": True, "self_defence": {"block_new_entries": False},
                                        "detectors": {"thin_spot_oracle_pump": {"triggered": True}}}],
                o2_front_run_magnet={"active": True, "coin": "SOL", "direction": "SHORT", "entry_px": "100", "cover_target_px": "98.5",
                                     "gross_move_pct": "0.015", "round_trip_cost_pct": "0.0017"})


@pytest.fixture
def state(tmp_path):
    return tmp_path


def load(d, **kw):
    return b.load_state_sources(d, now_ms=NOW, **kw)


def status(loaded):
    return {s["name"]: s["status"] for s in loaded["sources"]}


def test_missing_files_are_reported_absent_and_nothing_is_invented(state):
    loaded = load(state)
    assert set(status(loaded).values()) == {"ABSENT"} and len(loaded["sources"]) == len(b.SOURCES) == 14
    assert loaded["candidates"] == [] and loaded["context"] == b.empty_context() and loaded["state_present"] is True
    assert b.load_state_sources(state / "nope", now_ms=NOW)["state_present"] is False


def test_origin_is_live_public_only_with_recorder_provenance_else_local_verified(state):
    put(state, "usd_rate_map.json", rate_map())
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["local_verified"]        # sealed locally, but nothing says it was measured live
    put(state, "venue_measurements.json", base("apex.venue_measurements_live.v1", now_ms=NOW, recorders_provenance={"r1_usd_rate_map": "live_public"}))
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["live_public"]
    put(state, "venue_measurements.json", base("apex.venue_measurements_live.v1", now_ms=NOW, recorders_provenance={"r1_usd_rate_map": "offline_sample"}))
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["offline_sample"]        # the recorder itself says fixture: quarantined


def test_r1_rate_map_becomes_a_tier_two_financed_carry_candidate(state):
    put(state, "usd_rate_map.json", rate_map())
    put(state, "venue_measurements.json", base("apex.venue_measurements_live.v1", now_ms=NOW, recorders_provenance={"r1_usd_rate_map": "live_public"}))
    loaded = load(state)
    (raw,) = loaded["candidates"]
    assert raw["source_engine"] == "R1" and raw["direction"] == "NEUTRAL_ARB" and raw["financed"] is True and raw["data_origin"] == "live_public"
    assert raw["raw_edge_bp"] == ((D("10.35") - D("0.5696")) * 100 * 30 / 365).quantize(D("0.000001")) and raw["est_cost_bp"] == D(26)
    assert raw["notional_basis"] == "REFERENCE"
    out = b.fuse_candidates(loaded["candidates"], as_of_ms=NOW, context=loaded["context"])
    (e,) = out["live_actionable_queue"]
    assert e["tier"] == 2 and e["r1_note"] == "R1_ALREADY_CHEAPEST" and e["confidence_source"] == "DEFAULT_PRIOR"


def test_stressed_rate_map_blocks_its_own_carry_candidate(state):
    put(state, "usd_rate_map.json", rate_map(allow=False))
    loaded = load(state)
    out = b.fuse_candidates(loaded["candidates"], as_of_ms=NOW, context=loaded["context"])
    assert out["live_actionable_queue"] == [] and list(reasons(out).values()) == [[b.R_R1_STRESS]]


def test_tampered_unsealed_invalid_and_hostile_files_are_not_used(state):
    body = rate_map()
    sealed = seal(body)
    sealed["summary"]["headline_net_spread_pct"] = "99"                       # edited after sealing
    (state / "usd_rate_map.json").write_text(json.dumps(sealed), encoding="utf-8")
    put(state, "intel_summary.json", intel(), sealed=False)                    # never sealed
    put(state, "master_couplings.json", base("apex.wrong.v1", now_ms=NOW))       # wrong schema
    (state / "liq_oracle_desk.json").write_text('{"schema": NaN}', encoding="utf-8")        # NaN constant
    (state / "meme_shield_desk.json").write_text('{"a": 1, "a": 2}', encoding="utf-8")      # duplicate key
    put(state, "regime_detector.json", {**base("apex.regime_detector.v1", now_ms=NOW), "live_order_capable": True})   # claims live capability
    st = status(load(state))
    assert st["usd_rate_map.json"] == "UNVERIFIED" and st["intel_summary.json"] == "UNVERIFIED" and st["master_couplings.json"] == "INVALID"
    assert st["liq_oracle_desk.json"] == "INVALID" and st["meme_shield_desk.json"] == "INVALID" and st["regime_detector.json"] == "INVALID"
    loaded = load(state)
    assert loaded["candidates"] == [] and loaded["context"] == b.empty_context()


def test_stale_files_contribute_vetoes_and_cuts_but_no_candidates_or_boosts(state):
    old = NOW - 10 * 3_600_000
    put(state, "usd_rate_map.json", rate_map(ts=old))
    put(state, "liq_oracle_desk.json", liq_desk(ts=old))
    put(state, "master_couplings.json", base("apex.master_couplings_live.v1", now_ms=old, couplings=[
        {"coupling_id": "C08_M2_INVERSE_FACTORY_BLACKLIST", "active": True, "veto": True, "symbol": "BADMINT", "direction": "BLACKLIST", "size_multiplier": "0"},
        {"coupling_id": "C07_X", "active": True, "veto": False, "symbol": "BTC", "direction": "LONG", "size_multiplier": "2", "input_origin": "live_public"},
        {"coupling_id": "C10_BOX_STRESS_X_ALL", "active": True, "veto": False, "symbol": "ALL_SLEEVES", "direction": "VETO", "size_multiplier": "0.2"}]))
    loaded = load(state)
    assert set(s for n, s in status(loaded).items() if s != "ABSENT") == {"STALE"} and loaded["candidates"] == []
    ctx = loaded["context"]
    assert ctx["blacklist"] == ["BADMINT"] and ctx["box_stress_multiplier"] == D("0.2") and ctx["couplings"] == []   # veto + cut kept, boost dropped
    assert ctx["o2"]["SOL"]["active"] is True and ctx["rates"]["cheapest_borrow_apr_pct"] is None


def test_intel_posture_blocks_even_when_stale_and_origin_follows_the_simulated_list(state):
    put(state, "intel_summary.json", intel(blocked=True, fixtures=["liq_oracle_desk"], ts=NOW - 10 * 3_600_000))
    put(state, "liq_oracle_desk.json", liq_desk())
    loaded = load(state)
    assert loaded["context"]["posture"]["new_risk_entries_blocked"] is True
    src = {s["name"]: s for s in loaded["sources"]}
    assert src["intel_summary.json"]["status"] == "STALE" and src["liq_oracle_desk.json"]["data_origin"] == "offline_sample"
    assert [c["data_origin"] for c in loaded["candidates"]] == ["offline_sample"]


def test_liq_desk_fixture_candidate_is_quarantined_while_its_vetoes_still_apply(state):
    put(state, "intel_summary.json", intel(fixtures=["liq_oracle_desk"]))
    put(state, "liq_oracle_desk.json", liq_desk())
    loaded = load(state)
    (raw,) = loaded["candidates"]
    assert raw["source_engine"] == "O2" and raw["raw_edge_bp"] == D(150) and raw["est_cost_bp"] == D(17) and raw["direction"] == "SHORT"
    ctx = loaded["context"]
    assert ctx["o2"]["SOL"] == {"active": True, "blocked_fade_sides": ["LONG"], "block_all_fades": True}
    assert ctx["o4"]["PUMP"] == {"active": True, "push_direction": "LONG", "block_new_entries": False}
    out = b.fuse_candidates(loaded["candidates"] + [cand(symbol="SOL", direction="LONG"), cand(symbol="PUMP", direction="LONG")],
                            as_of_ms=NOW, context=ctx)
    assert out["live_actionable_queue"] == []                                   # fixture quarantined, real SOL-LONG and PUMP-LONG vetoed
    assert [e["source_engine"] for e in out["shadow_model_queue"]] == ["O2"] and out["shadow_model_queue"][0]["tier"] == 3


def test_desk_snapshot_without_positive_live_evidence_is_treated_as_a_fixture(state):
    put(state, "liq_oracle_desk.json", liq_desk())                                  # no intel summary at all
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["offline_sample"]
    put(state, "intel_summary.json", intel(upstreams={"liq_oracle_desk": {"status": "SIMULATED", "origin": "offline_fixture", "integrity": "VERIFIED"}}))
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["offline_sample"]
    put(state, "intel_summary.json", intel(upstreams={"liq_oracle_desk": {"status": "OK", "origin": None, "integrity": "FINGERPRINTED"}}))
    assert [c["data_origin"] for c in load(state)["candidates"]] == ["offline_sample"]  # integrity must be VERIFIED too


def test_desk_snapshot_positively_listed_as_live_reaches_the_live_queue(state):
    put(state, "intel_summary.json", intel(upstreams={"liq_oracle_desk": {"status": "OK", "origin": None, "integrity": "VERIFIED"}}))
    put(state, "liq_oracle_desk.json", liq_desk())
    loaded = load(state)
    assert [c["data_origin"] for c in loaded["candidates"]] == ["local_verified"]
    out = b.fuse_candidates(loaded["candidates"], as_of_ms=NOW, context=loaded["context"])
    (e,) = out["live_actionable_queue"]
    assert e["source_engine"] == "O2" and e["direction"] == "SHORT" and e["tier"] == 3 and e["evidence_class"] == "LOCAL_VERIFIED"
    assert D(e["net_edge_bp"]) == D(133)                                              # 150 bp gross move less 17 bp round trip, a cascade-follow SHORT


def test_liq_desk_magnet_with_inconsistent_price_geometry_is_skipped(state):
    desk = liq_desk()
    desk["o2_front_run_magnet"]["gross_move_pct"] = "0.05"
    put(state, "liq_oracle_desk.json", desk)
    assert load(state)["candidates"] == []


def test_couplings_feed_vetoes_boosts_and_the_c10_cut_with_origin_rules(state):
    rows = [
        {"coupling_id": "C08_M2_INVERSE_FACTORY_BLACKLIST", "active": True, "veto": True, "symbol": "BADMINT", "direction": "BLACKLIST", "size_multiplier": "0"},
        {"coupling_id": "C14_O1_X_MEME_COLLAPSE_LIQ", "active": True, "veto": True, "symbol": "POPCAT", "direction": "EXIT", "size_multiplier": "0"},
        {"coupling_id": "C11_O2_CASCADE_VETO_X_FADE", "active": True, "veto": True, "symbol": "SOL", "direction": "VETO", "size_multiplier": "0"},
        {"coupling_id": "C04_TWAP_X_FADE_VETO", "active": True, "veto": True, "symbol": "xyz:NVDA", "direction": "VETO", "size_multiplier": "0"},
        {"coupling_id": "C10_BOX_STRESS_X_ALL", "active": True, "veto": False, "symbol": "ALL_SLEEVES", "direction": "VETO", "size_multiplier": "0.2"},
        {"coupling_id": "C07_LIVE", "active": True, "veto": False, "symbol": "BTC", "direction": "LONG", "size_multiplier": "2", "input_origin": "live_public"},
        {"coupling_id": "C03_FIXTURE", "active": True, "veto": False, "symbol": "ETH", "direction": "LONG", "size_multiplier": "1.25", "input_origin": "offline_sample"},
        {"coupling_id": "C99_INACTIVE", "active": False, "veto": True, "symbol": "NOPE", "direction": "VETO", "size_multiplier": "0"}]
    put(state, "master_couplings.json", base("apex.master_couplings_live.v1", now_ms=NOW, couplings=rows))
    ctx = load(state)["context"]
    assert ctx["blacklist"] == ["BADMINT"] and ctx["c14_exit"] == ["POPCAT"] and "NOPE" not in ctx["blacklist"] and ctx["fade_veto"] == {"NVDA": "C04_TWAP_FADE_VETO"}
    out = fuse([cand(symbol="BTC"), cand(symbol="ETH", desk_id="e"), cand(symbol="SOL", is_fade=True, desk_id="s"), cand(symbol="BADMINT", desk_id="m")], ctx)
    q = {e["symbol"]: e for e in out["live_actionable_queue"]}
    assert set(q) == {"BTC", "ETH"} and D(q["BTC"]["size_multiplier"]) == D("0.4") and D(q["ETH"]["size_multiplier"]) == D("0.2")  # fixture boost ignored, C10 once


def test_regime_connector_meme_shield_and_golive_context(state):
    put(state, "regime_detector.json", base("apex.regime_detector.v1", now_ms=NOW, regime="CORRELATION_BREAKDOWN_CRISIS", recommended_gross_cap_multiplier="0.50"))
    put(state, "meme_shield_desk.json", base("apex.meme_desk.v1", now_ms=NOW, shield_evaluations=[
        {"asset": "RUG", "allowed": False}, {"asset": "OK", "allowed": True}]))
    put(state, "multi_venue_golive_connector.json", base("apex.multi_venue_golive_connector.v1", generated_at_ms=NOW, guards=[
        {"venue_id": "drift", "status": "HARD_BLOCKED"}, {"venue_id": "icmarkets_mt5", "status": "DEMO_ONLY"}, {"venue_id": "shady_dex", "status": "HARD_BLOCKED"}],
        venues=[{"venue_id": "hyperliquid", "status": "ACTIVE"}], summary={"active_venues_count": 14, "guards_verified": 2}))
    put(state, "zero_collateral_golive.json", base("apex.zero_collateral_golive.v1", as_of_ms=NOW, pre_account_readiness_summary={
        "only_real_account_connection_remaining": True, "stage_1_total": 7, "stage_1_engineering_avg_pct": "100.00"}))
    ctx = load(state)["context"]
    assert ctx["regime"]["size_multiplier"] == D("0.5") and ctx["regime"]["source"] == "regime_detector"
    assert ctx["meme_shield_deny"] == ["RUG"] and "shady_dex" in ctx["venue_guards"]["hard_blocked"]
    out = fuse([cand(symbol="RUG"), cand(symbol="OK", desk_id="ok"), cand(venue="shady_dex", desk_id="x")], ctx)
    assert [e["symbol"] for e in out["live_actionable_queue"]] == ["OK"] and D(out["live_actionable_queue"][0]["size_multiplier"]) == D("0.5")


def test_regime_floor_clamps_extreme_cuts(state):
    put(state, "regime_detector.json", base("apex.regime_detector.v1", now_ms=NOW, recommended_gross_cap_multiplier="0.05"))
    assert load(state)["context"]["regime"]["size_multiplier"] == D("0.15")


def test_disk_guards_can_only_add_never_remove_the_builtin_ones(state):
    put(state, "multi_venue_golive_connector.json", base("apex.multi_venue_golive_connector.v1", generated_at_ms=NOW, guards=[]))
    ctx = load(state)["context"]
    doc = b.build_cross_desk_bridge_snapshot(candidates=[cand(venue="drift"), cand(venue="icmarkets_mt5", desk_id="m")], context=ctx, now_ms=NOW, load_state=False)
    assert doc["live_actionable_queue"] == [] and ids(doc["shadow_model_queue"]) and "drift" in doc["context_summary"]["venue_guards"]["hard_blocked"]
    assert "icmarkets_mt5" in doc["context_summary"]["venue_guards"]["demo_only"]


def test_atomic_engine_decisions_are_tier_one_fixtures_in_the_shadow_queue(state):
    ok = {"pattern": "FL01_MULTI_DEX_ATOMIC_ARB", "scenario_id": "fl01-test", "chain": "ARBITRUM", "verdict": "EXECUTE_SHADOW", "is_risk_reduction": False,
          "directional_capital_units": "0", "economics": {"principal_units": "1000000000", "gross_profit_units": "5000000", "net_profit_units": "4000000",
                                                           "revert_gate": {"passed": True}}}
    skip = [{**ok, "verdict": "REFUSED"}, {**ok, "directional_capital_units": "5"}, {**ok, "pattern": "XX99_OTHER"}, {**ok, "is_risk_reduction": True}]
    put(state, "atomic_flash_loan_engine.json", base("apex.atomic_flash_loan_engine.v1", generated_at_ms=NOW - 100, decisions=[ok] + skip))
    loaded = load(state)
    (raw,) = loaded["candidates"]
    assert raw["raw_edge_bp"] == D(50) and raw["est_cost_bp"] == D(10) and raw["capital_required_usd"] == 0 and raw["data_origin"] == "offline_sample"
    out = b.fuse_candidates(loaded["candidates"], as_of_ms=NOW, context=loaded["context"])
    assert out["live_actionable_queue"] == [] and out["shadow_model_queue"][0]["tier"] == 1 and out["shadow_model_queue"][0]["direction"] == "ATOMIC_FLASH"


def test_atomic_principals_beyond_the_usd_sanity_bound_still_load_as_exact_ratios(state):
    wei = {"pattern": "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ", "scenario_id": "fl02-wei", "chain": "BASE", "verdict": "EXECUTE_SHADOW",
           "is_risk_reduction": False, "directional_capital_units": "0",
           "economics": {"principal_units": "5000000000000000000000", "gross_profit_units": "25000000000000000000",
                         "net_profit_units": "20000000000000000000", "revert_gate": {}}}
    bad = [{**wei, "economics": {**wei["economics"], "principal_units": "1e21"}}, {**wei, "economics": {**wei["economics"], "principal_units": "0"}},
           {**wei, "economics": {**wei["economics"], "net_profit_units": "30000000000000000000"}}]
    put(state, "atomic_flash_loan_engine.json", base("apex.atomic_flash_loan_engine.v1", generated_at_ms=NOW, decisions=[wei] + bad))
    (raw,) = load(state)["candidates"]
    assert raw["raw_edge_bp"] == D(50) and raw["est_cost_bp"] == D(10) and raw["venue"] == "base" and raw["source_engine"].startswith("FL02")


def test_research_verdict_files_gate_but_never_create_candidates(state):
    put(state, "missed_frontiers_f01_f08.json", base("apex.missed_frontiers_f01_f08.v1", generated_at_ms=NOW, frontiers=[
        {"frontier_id": "F01", "verdict": {"edge_status": "FAILS_PRE_REGISTERED_BAR"}},
        {"frontier_id": "F03", "verdict": {"edge_status": "PASSES_DEV_BAR_FORWARD_ONLY"}}]))
    put(state, "shizu_plus_alpha_lab.json", base("apex.shizu_plus_alpha_lab.v1", wave="37-A", strategies=[
        {"strategy_id": "SP02_KAUFMAN_ER_MULTI_HORIZON_TREND", "verdict": "BORDERLINE_SHADOW"},
        {"strategy_id": "SP06_XS_EFFICIENCY_MOMENTUM_NEUTRAL", "verdict": "PROMISING_POSITIVE_OOS"}], now_ms=NOW))
    put(state, "detective_file_h1_h16.json", base("apex.detective_file_h1_h16.v1", now_ms=NOW, holes={
        "H5": {"research": {"status": "DEVELOPMENT_REPLAYED", "metrics": {"oos_sharpe": "1.2"}}},
        "H6": {"research": {"status": "DEVELOPMENT_REPLAYED", "metrics": {"oos_sharpe": "-0.4"}}},
        "H9": {"research": {"status": "UNREGISTERED", "metrics": None}}}))
    loaded = load(state)
    assert loaded["candidates"] == []
    rv = loaded["context"]["research_verdicts"]
    assert {k: v["passes"] for k, v in rv.items()} == {"F01": False, "F03": True, "SP02": False, "SP06": True, "H5": True, "H6": False, "H9": False}
    engines = [("F01", "NEUTRAL_ARB"), ("F03", "NEUTRAL_ARB"), ("SP02", "LONG"), ("SP06", "SHORT"), ("H5", "NEUTRAL_ARB"), ("H6", "NEUTRAL_ARB"), ("H9", "LONG")]
    out = fuse([cand(source_engine=e, direction=d, desk_id=e, symbol=f"S{i}") for i, (e, d) in enumerate(engines)], loaded["context"])
    assert sorted(e["desk_id"] for e in out["live_actionable_queue"]) == ["F03", "H5", "SP06"]
    assert sorted(e["desk_id"] for e in out["shadow_model_queue"]) == ["F01", "H6", "H9", "SP02"]


def test_nextgen_infra_kit_is_provenance_only(state):
    put(state, "nextgen_zero_cap_infra_kit.json", base("apex.nextgen_zero_cap_infra_kit.v1", as_of_ms=NOW, all_primitives_verified=True,
                                                       primitives={"solana_alt_and_multipath": {}, "sui_gas_coin_pool_and_equivocation_guard": {}}))
    loaded = load(state)
    assert loaded["candidates"] == [] and loaded["notes"]["infra"]["all_primitives_verified"] is True and len(loaded["notes"]["infra"]["primitives"]) == 2


def test_build_snapshot_merges_disk_and_injected_inputs_and_stays_verifiable(state):
    put(state, "usd_rate_map.json", rate_map())
    put(state, "intel_summary.json", intel())
    doc = b.build_cross_desk_bridge_snapshot(state_dir=state, now_ms=NOW, candidates=[cand(desk_id="inj")],
                                             context={"blacklist": ["BTC"]})
    assert b.verify_cross_desk_bridge_snapshot(doc) is True and doc["state_present"] is True
    assert [e["source_engine"] for e in doc["live_actionable_queue"]] == ["R1"] and doc["summary"]["reason_counts"][b.R_C08] == 1  # injected veto tightened the disk context
    assert {s["name"]: s["candidates_ingested"] for s in doc["sources"]}["usd_rate_map.json"] == 1
    no_floats(json.dumps(doc))


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def test_resolve_state_dir_prefers_explicit_then_env_and_refuses_mainnet_testnet(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    assert b.resolve_state_dir(explicit) == explicit
    envdir = tmp_path / "envstate"
    envdir.mkdir()
    monkeypatch.setenv("APEX_STATE_DIR", str(envdir))
    assert b.resolve_state_dir() == envdir
    for forbidden in ("mainnet", "testnet", ".git"):
        bad = tmp_path / "state" / forbidden
        bad.mkdir(parents=True)
        assert b.resolve_state_dir(bad) is None
        monkeypatch.setenv("APEX_STATE_DIR", str(bad))
        assert b.resolve_state_dir() != bad
    assert b.resolve_state_dir(tmp_path / "missing") is None


def test_main_worktree_state_resolves_through_the_git_pointer(tmp_path):
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    (main / "state").mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {(main / '.git' / 'worktrees' / 'wt').as_posix()}\n", encoding="utf-8")
    assert b._main_checkout_of(wt) == main
    assert b._main_checkout_of(tmp_path) is None


def test_strict_reader_rejects_oversize_symlink_and_forbidden_paths(tmp_path):
    big = tmp_path / "big.json"
    big.write_text('{"a":"' + "x" * 100 + '"}', encoding="utf-8")
    assert b._read_strict_json(big) == {"a": "x" * 100}
    assert b._read_strict_json(tmp_path / "nope.json") is None
    mainnet = tmp_path / "mainnet"
    mainnet.mkdir()
    (mainnet / "x.json").write_text("{}", encoding="utf-8")
    assert b._read_strict_json(mainnet / "x.json") is None


# ---------------------------------------------------------------------------
# Producer-shape compatibility: real engine snapshots must load, verify and be understood
# ---------------------------------------------------------------------------
def _dump(d: Path, name, snapshot, canonical=None):
    # each producer serialises with its own canonical writer (Decimal -> exact string); the seal is over that text
    (d / name).write_text(canonical(snapshot) if canonical else json.dumps(snapshot), encoding="utf-8")


def test_real_producer_snapshots_load_verified_and_are_understood(tmp_path):
    from apex import atomic_flash_loan_engine as atomic_engine
    from apex import detective_file_h1_h16_engine as detective
    from apex import missed_frontiers_f01_f08_engine as frontiers
    from apex import nextgen_zero_cap_infra_kit as nextgen
    bogus = tmp_path / "no-such-dir"
    _dump(tmp_path, "atomic_flash_loan_engine.json", atomic_engine.build_snapshot(now_ms=NOW))
    _dump(tmp_path, "detective_file_h1_h16.json", detective.build_detective_file_snapshot(data_dir=bogus, state_dir=bogus, now_ms=NOW))
    _dump(tmp_path, "missed_frontiers_f01_f08.json", frontiers.build_missed_frontiers_snapshot(data_dir=bogus, state_dir=bogus, now_ms=NOW),
          canonical=frontiers.canonical_json)
    _dump(tmp_path, "nextgen_zero_cap_infra_kit.json", nextgen.build_nextgen_zero_cap_infra_snapshot(now_ms=NOW))
    loaded = load(tmp_path)
    src = {s["name"]: s for s in loaded["sources"]}
    for name in ("atomic_flash_loan_engine.json", "detective_file_h1_h16.json", "missed_frontiers_f01_f08.json", "nextgen_zero_cap_infra_kit.json"):
        assert src[name]["status"] == "LOADED" and src[name]["integrity_verified"] is True, name
    produced = json.loads((tmp_path / "atomic_flash_loan_engine.json").read_text(encoding="utf-8"))["decisions"]
    expected = [d for d in produced if d["verdict"] == "EXECUTE_SHADOW" and d["directional_capital_units"] == "0" and not d["is_risk_reduction"]
                and int(d["economics"]["principal_units"]) > 0 and int(d["economics"]["gross_profit_units"]) >= int(d["economics"]["net_profit_units"])]
    assert len(expected) > 0 and len(loaded["candidates"]) == len(expected)           # every shadow-executable decision, nothing silently dropped
    assert all(c["data_origin"] == "offline_sample" and c["direction"] == "ATOMIC_FLASH" for c in loaded["candidates"])
    # the detective producer attaches a research block only to the archive-backed holes H5-H13; the others carry no verdict to gate on
    assert set(loaded["context"]["research_verdicts"]) == {f"F0{i}" for i in range(1, 9)} | {f"H{i}" for i in range(5, 14)}
    assert loaded["notes"]["infra"]["all_primitives_verified"] is True
    doc = b.build_cross_desk_bridge_snapshot(state_dir=tmp_path, now_ms=NOW)
    assert b.verify_cross_desk_bridge_snapshot(doc) is True and doc["live_actionable_queue"] == []
    assert doc["summary"]["shadow_model_count"] == len(loaded["candidates"]) and all(e["tier"] == 1 for e in doc["shadow_model_queue"])


# ---------------------------------------------------------------------------
# Real state/ smoke test (runs only where the main checkout's state is present)
# ---------------------------------------------------------------------------
def test_live_state_smoke_invariants_hold_on_whatever_is_on_disk():
    root = b.resolve_state_dir()
    if root is None:
        pytest.skip("no state directory on this machine")
    doc = b.build_cross_desk_bridge_snapshot(state_dir=root, now_ms=int(time.time() * 1000))
    assert b.verify_cross_desk_bridge_snapshot(doc) is True
    raw = json.dumps(doc)
    no_floats(raw)
    assert str(root) not in raw and "C:\\" not in raw and doc["live_order_capable"] is False and doc["edition_scope"] == b.EDITION_SCOPE
    assert [s["name"] for s in doc["sources"]] == [n for n, _, _ in b.SOURCES]
    for s in doc["sources"]:
        assert s["status"] in {"ABSENT", "INVALID", "UNVERIFIED", "STALE", "LOADED"}
        if s["status"] in ("LOADED", "STALE"):
            assert s["integrity_verified"] is True and s["data_origin"] in b.DATA_ORIGINS
    for e in doc["live_actionable_queue"]:
        assert e["data_origin"] != "offline_sample" and e["venue"] not in ("drift", "icmarkets_mt5") and e["order_capable"] is False
    assert all("drift" not in e["venue"].lower() for e in doc["live_actionable_queue"] + doc["shadow_model_queue"])
    assert "drift" in doc["context_summary"]["venue_guards"]["hard_blocked"] and "icmarkets_mt5" in doc["context_summary"]["venue_guards"]["demo_only"]
