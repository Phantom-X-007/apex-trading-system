"""Wave 28-D: Unified Opportunity Radar (all 10 desks, all 11 bots, all 15 couplings).

Offline, deterministic, no network. Expected values below are computed with independent integer and
``Fraction`` arithmetic rather than by re-using the module's own Decimal helpers.
"""
from __future__ import annotations

import ast
import json
import math
import random
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from apex import unified_opportunity_radar as R

ROOT = Path(__file__).resolve().parents[1]
NOW = R.SAMPLE_NOW_MS
D = Decimal
ONE_E6 = 10**6
FAST_OK = {"box_stress_bp": "10", "box_stress_obs_ts_ms": NOW - 1_000}  # keeps borrow-funded rows un-vetoed


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def mk(oid="T-1", family="SOL_JITO_CLMM_DLMM", **kw):
    row = {
        "opportunity_id": oid, "family": family, "asset": "SOL", "venue": "orca_whirlpool",
        "obs_ts_ms": NOW - 1_000, "notional_usd": "10000", "gross_edge_bp": "100", "confidence": "0.5",
    }
    row.update(kw)
    return row


def run(cands, context=None, **kw):
    return R.build_unified_opportunity_radar(cands, now_ms=kw.pop("now_ms", NOW), context=context, **kw)


def one(snap, oid):
    return next(r for r in snap["opportunities"] if r["opportunity_id"] == oid)


def codes(snap):
    return sorted({r["code"] for r in snap["rejected"]})


def decision(symbol, *, active=True, veto=False, direction="LONG", conviction="0.8", mult="1", ts=NOW - 1_000):
    return {"symbol": symbol, "decision_ts_ms": ts, "active": active, "veto": veto, "direction": direction,
            "conviction": conviction, "size_multiplier": mult}


def ctx(decisions=None, **extra):
    out = dict(FAST_OK)
    if decisions is not None:
        out["couplings"] = {"decision_ts_ms": NOW - 1_000, "decisions": decisions}
    return out | extra


def ceil6(value: Fraction) -> D:
    return D(math.ceil(value * ONE_E6)) / D(ONE_E6)


def frac(text) -> Fraction:
    return Fraction(D(str(text)))


def walk(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from walk(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk(value)
    else:
        yield obj


@pytest.fixture(scope="module")
def sample():
    return R.sample_unified_opportunity_radar(NOW)


# ---------------------------------------------------------------------------------------------
# boundaries
# ---------------------------------------------------------------------------------------------
def test_hard_flags_schema_and_every_row_is_order_incapable(sample):
    assert R.PAPER_SHADOW_ONLY is True
    assert R.LIVE_ORDER_CAPABLE is False
    assert R.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert R.SCHEMA == sample["schema"] == "apex.unified_opportunity_radar.v1"
    assert sample["paper_shadow_only"] is True and sample["live_order_capable"] is False
    assert sample["invariants"]["live_order_capable"] is False
    assert all(row["live_order_capable"] is False for row in sample["opportunities"])
    assert len(sample["snapshot_sha256"]) == 64


def test_module_imports_only_stdlib_and_nothing_live():
    tree = ast.parse((ROOT / "apex" / "unified_opportunity_radar.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add((node.module or "").split(".")[0])
    stdlib = {"__future__", "argparse", "copy", "hashlib", "hmac", "json", "math", "re", "decimal", "fractions",
              "typing"}
    assert imported <= stdlib, imported - stdlib
    assert not any(name.startswith("apex") for name in imported)  # in particular: nothing from apex.live
    for forbidden in ("socket", "subprocess", "os", "time", "datetime", "random", "urllib", "http", "requests"):
        assert forbidden not in imported


def test_catalogs_match_the_repo_sources_of_truth():
    from apex import app_stance_auditor, intel_aggregator, master_couplings_engine

    board = intel_aggregator.aggregate_institutional_intel({}, now_ms=NOW)["master_desks_board"]
    assert R.DESK_IDS == tuple(desk["desk_id"] for desk in board["desks"]) and len(R.DESK_IDS) == 10
    assert R.BOT_IDS == app_stance_auditor.STANDALONE_BOT_DIRS and len(R.BOT_IDS) == 11
    assert R.ALL_COUPLING_IDS == master_couplings_engine.ALL_COUPLING_IDS
    assert tuple(spec.cid for spec in R.COUPLING_SPECS) == R.ALL_COUPLING_IDS and len(R.ALL_COUPLING_IDS) == 15
    assert R.CLOSED_FAILED_FAMILIES == (
        "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers", "xyz_mom", "stopgrid")
    owners = {(info["owner_kind"], info["owner_id"]) for info in R.FAMILY_CATALOG.values()}
    assert {o for k, o in owners if k == "desk"} == set(R.DESK_IDS)
    assert {o for k, o in owners if k == "bot"} == set(R.BOT_IDS)
    assert all(f"M{n}_" in " ".join(R.FAMILY_CATALOG) for n in range(1, 11))


# ---------------------------------------------------------------------------------------------
# coverage and ranking
# ---------------------------------------------------------------------------------------------
def test_sample_covers_all_10_desks_11_bots_15_couplings(sample):
    assert [d["desk_id"] for d in sample["desks"]] == list(R.DESK_IDS)
    assert [b["bot_id"] for b in sample["bots"]] == list(R.BOT_IDS)
    assert all(d["status"] == "COVERED" and d["ranked"] >= 1 for d in sample["desks"])
    assert all(b["status"] == "COVERED" and b["ranked"] >= 1 for b in sample["bots"])
    assert sample["summary"]["desks_covered"] == 10 and sample["summary"]["bots_covered"] == 11
    assert [c["coupling_id"] for c in sample["couplings"]] == list(R.ALL_COUPLING_IDS)
    assert all(c["status"] != "NOT_EVALUATED" for c in sample["couplings"])
    assert sample["summary"]["couplings_evaluated"] == 15
    meme_families = {r["family"] for r in sample["opportunities"] if r["desk_id"] == "meme"}
    assert {"M1_BLOCK0_SNIPER", "M3_SMART_WALLET_COPY", "M5_SHORT_THE_ROT", "M8_CEX_LISTING_SNIPER"} <= meme_families


def test_an_empty_radar_is_valid_and_fully_staged():
    snap = run([])
    assert snap["opportunities"] == [] and snap["summary"]["ranked_count"] == 0
    assert all(d["status"] == "STAGED" for d in snap["desks"]) and all(b["status"] == "STAGED" for b in snap["bots"])
    assert all(c["status"] == "NOT_EVALUATED" for c in snap["couplings"])
    assert R.verify_unified_opportunity_radar(snap)


def test_ranking_is_contiguous_ordered_and_clean(sample):
    rows = sample["opportunities"]
    ranked = [r for r in rows if r["rank"] is not None]
    assert [r["rank"] for r in ranked] == list(range(1, len(ranked) + 1))
    assert rows[: len(ranked)] == ranked  # ranked rows come first
    keys = [(-D(r["risk_adjusted_score"]), -D(r["net_edge_bp"]), -D(r["expected_net_usd"]), r["opportunity_id"])
            for r in ranked]
    assert keys == sorted(keys)
    assert sorted(r["net_edge_rank"] for r in ranked) == list(range(1, len(ranked) + 1))
    by_edge = sorted(ranked, key=lambda r: r["net_edge_rank"])
    assert [D(r["net_edge_bp"]) for r in by_edge] == sorted((D(r["net_edge_bp"]) for r in ranked), reverse=True)
    for r in ranked:
        assert r["posture"] in ("ACTIONABLE_SHADOW", "WATCH") and D(r["net_edge_bp"]) > 0 and not r["active_vetoes"]
    for r in rows[len(ranked):]:
        assert r["rank"] is None and r["net_edge_rank"] is None and r["actionable"] is False
    assert sample["summary"]["top_opportunity_id"] == ranked[0]["opportunity_id"]


def test_ranking_and_hash_are_input_order_independent():
    inputs = R.sample_radar_inputs(NOW)
    base = run(inputs["candidates"], inputs["context"])
    for seed in (1, 2, 3):
        shuffled = list(inputs["candidates"])
        random.Random(seed).shuffle(shuffled)
        assert run(shuffled, inputs["context"])["snapshot_sha256"] == base["snapshot_sha256"]
    assert run(list(reversed(inputs["candidates"])), inputs["context"]) == base


def test_ties_break_on_net_edge_then_opportunity_id():
    snap = run([mk("T-B"), mk("T-A"), mk("T-C")])
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-A", "T-B", "T-C"]
    snap = run([mk("T-HI", gross_edge_bp="200", confidence="0.25"), mk("T-LO", gross_edge_bp="100", confidence="0.5")])
    # equal risk-adjusted score (hair-cut 5 % each): 190 * .25 = 47.5 vs 95 * .5 = 47.5 -> higher net edge first
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-HI", "T-LO"]
    assert D(one(snap, "T-HI")["risk_adjusted_score"]) == D(one(snap, "T-LO")["risk_adjusted_score"])


def test_min_net_edge_selects_watch_and_negative_postures():
    snap = run([mk("T-OK", gross_edge_bp="3"), mk("T-WATCH", gross_edge_bp="2.1"),
                mk("T-NEG", gross_edge_bp="1", costs={"dex_fee_bp": "5"})])
    assert D(one(snap, "T-OK")["net_edge_bp"]) == D("2.85") and one(snap, "T-OK")["posture"] == "ACTIONABLE_SHADOW"
    watch = one(snap, "T-WATCH")  # 2.1 - ceil6(2.1 * 5 %) = 1.995 < the 2 bp floor
    assert D(watch["net_edge_bp"]) == D("1.995") and watch["posture"] == "WATCH" and watch["rank"] is not None
    assert watch["actionable"] is False and snap["summary"]["actionable_count"] == 1
    neg = one(snap, "T-NEG")
    assert neg["posture"] == "NEGATIVE_EDGE" and neg["rank"] is None and D(neg["net_edge_bp"]) < 0
    assert D(neg["risk_adjusted_score"]) < 0  # a loss is never boosted
    lowered = one(run([mk("T-WATCH", gross_edge_bp="2.1")], min_net_edge_bp="0"), "T-WATCH")
    assert lowered["posture"] == "ACTIONABLE_SHADOW"


# ---------------------------------------------------------------------------------------------
# exact Decimal net edge
# ---------------------------------------------------------------------------------------------
def test_every_sample_row_obeys_net_equals_gross_minus_all_in(sample):
    for row in sample["opportunities"]:
        parts = sum((D(v) for v in row["cost_breakdown_bp"].values()), D(0))
        assert D(row["all_in_cost_bp"]) == parts
        assert D(row["net_edge_bp"]) == D(row["gross_edge_bp"]) - D(row["all_in_cost_bp"])
        assert set(row["cost_breakdown_bp"]) == set(R._COST_KEYS)


def test_exact_all_in_cost_model_with_every_component():
    notional, gross = 20_000, "150.5"
    jito = {"floor_lamports": 100_000, "profit_share_bp": "2500", "sol_usd": "171.25"}
    gas = {"gas_units": 300_000, "base_fee_gwei": "0.75", "priority_tip_gwei": "2", "pga_profit_share_bp": "1000",
           "native_usd": "3100"}
    costs = {"dex_fee_bp": "4.5", "perp_fee_bp": "3", "funding_drag_bp": "1.25", "slippage_bp": "2.75",
             "other_fixed_usd": "7", "flash": {"lender": "aave", "claimed_fee_bp": "5"}, "jito": jito, "evm_gas": gas}
    row = one(run([mk(notional_usd=str(notional), gross_edge_bp=gross, costs=costs)]), "T-1")

    profit = Fraction(notional) * frac(gross) / 10_000
    haircut = ceil6(frac(gross) * frac("0.05"))
    other = ceil6(Fraction(7) * 10_000 / notional)
    lamports = max(100_000, math.ceil(profit * 10**9 * 2500 / (frac("171.25") * 10_000)))
    jito_bp = ceil6(Fraction(lamports) * frac("171.25") / 10**9 * 10_000 / notional)
    base_usd = Fraction(300_000) * frac("0.75") * Fraction(1, 10**9) * 3100
    tip_usd = max(Fraction(300_000) * 2 * Fraction(1, 10**9) * 3100, profit * 1000 / 10_000)
    gas_bp = ceil6((base_usd + tip_usd) * 10_000 / notional)
    expected = {
        "dex_fee_bp": D("4.5"), "perp_fee_bp": D("3"), "funding_drag_bp": D("1.25"), "slippage_bp": D("2.75"),
        "slippage_haircut_bp": haircut, "flash_fee_bp": D("5"), "jito_tip_bp": jito_bp, "evm_gas_pga_bp": gas_bp,
        "other_fixed_bp": other,
    }
    assert {k: D(v) for k, v in row["cost_breakdown_bp"].items()} == expected
    assert D(row["all_in_cost_bp"]) == sum(expected.values(), D(0))
    assert D(row["net_edge_bp"]) == D(gross) - sum(expected.values(), D(0))
    assert expected["slippage_haircut_bp"] == D("7.525") and expected["other_fixed_bp"] == D("3.5")


def test_costs_round_up_never_down():
    row = one(run([mk(gross_edge_bp="33.333333")]), "T-1")
    assert D(row["cost_breakdown_bp"]["slippage_haircut_bp"]) == D("1.666667")  # 1.66666665 -> ceil, not half-even
    row = one(run([mk(gross_edge_bp="0.000001", costs={"other_fixed_usd": "0.000003"}, notional_usd="3")]), "T-1")
    assert D(row["cost_breakdown_bp"]["other_fixed_bp"]) == D("0.01")  # 0.01 bp exact
    row = one(run([mk(notional_usd="7", costs={"other_fixed_usd": "1"})]), "T-1")
    assert D(row["cost_breakdown_bp"]["other_fixed_bp"]) == ceil6(Fraction(10_000, 7)) == D("1428.571429")


def test_negative_gross_edge_has_no_haircut_and_is_never_actionable():
    row = one(run([mk(gross_edge_bp="-10")]), "T-1")
    assert D(row["cost_breakdown_bp"]["slippage_haircut_bp"]) == 0
    assert D(row["net_edge_bp"]) == -10 and row["posture"] == "NEGATIVE_EDGE"


def test_jito_dynamic_tip_floor_versus_profit_share():
    jito_share = {"floor_lamports": 10_000, "profit_share_bp": "2000", "sol_usd": "160"}
    row = one(run([mk(gross_edge_bp="200", costs={"jito": jito_share})]), "T-1")
    assert D(row["cost_breakdown_bp"]["jito_tip_bp"]) == D("40")  # 20 % of $200 profit
    jito_floor = {"floor_lamports": 5_000_000, "profit_share_bp": "0", "sol_usd": "160"}
    row = one(run([mk(gross_edge_bp="200", costs={"jito": jito_floor})]), "T-1")
    assert D(row["cost_breakdown_bp"]["jito_tip_bp"]) == D("0.8")  # floor 0.005 SOL = $0.80
    odd = {"floor_lamports": 1, "profit_share_bp": "3333", "sol_usd": "166.6667"}
    row = one(run([mk(gross_edge_bp="37.5", costs={"jito": odd})]), "T-1")
    profit = Fraction(10_000) * frac("37.5") / 10_000
    lamports = math.ceil(profit * 10**9 * 3333 / (frac("166.6667") * 10_000))
    assert D(row["cost_breakdown_bp"]["jito_tip_bp"]) == ceil6(Fraction(lamports) * frac("166.6667") / 10**9)


def test_evm_pga_gas_tip_is_the_larger_of_fixed_and_profit_share():
    gas = {"gas_units": 450_000, "base_fee_gwei": "0.9", "priority_tip_gwei": "1.5", "pga_profit_share_bp": "0",
           "native_usd": "2500"}
    fixed = one(run([mk(costs={"evm_gas": gas})]), "T-1")
    base = Fraction(450_000) * frac("0.9") / 10**9 * 2500
    tip = Fraction(450_000) * frac("1.5") / 10**9 * 2500
    assert D(fixed["cost_breakdown_bp"]["evm_gas_pga_bp"]) == ceil6((base + tip) * 10_000 / 10_000)
    bid = one(run([mk(gross_edge_bp="400", costs={"evm_gas": gas | {"pga_profit_share_bp": "5000"}})]), "T-1")
    share = Fraction(10_000) * 400 / 10_000 * Fraction(5000, 10_000)
    assert D(bid["cost_breakdown_bp"]["evm_gas_pga_bp"]) == ceil6((base + share) * 10_000 / 10_000)


# ---------------------------------------------------------------------------------------------
# flash-loan fees: Kamino ROUND_CEIL, 0 bp only for verified MarginFi V2
# ---------------------------------------------------------------------------------------------
def kamino(amount_raw, **flash):
    return mk(costs={"flash": {"lender": "kamino", "amount_raw": amount_raw, **flash}})


def test_kamino_fee_is_the_exact_ceiling_of_the_decoded_reserve_fee():
    amount = 1_234_567_891
    sf = 7 * 2**60 // 10_000 + 123_456_789  # deliberately not a round fraction
    protocol = max(1, -(-amount * sf // 2**60))
    row = one(run([kamino(amount, flash_loan_fee_sf=sf)]), "T-1")
    assert row["flash"]["source"] == "DECODED_RESERVE" and row["flash"]["fee_raw"] == protocol
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == ceil6(Fraction(protocol * 10_000, amount))
    assert not row["active_vetoes"]
    # a referral share is ADDED (ceiling, minimum 1 raw unit)
    row = one(run([kamino(amount, flash_loan_fee_sf=sf, referral_fee_bps=1500)]), "T-1")
    referral = max(1, -(-protocol * 1500 // 10_000))
    assert row["flash"]["fee_raw"] == protocol + referral
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == ceil6(Fraction((protocol + referral) * 10_000, amount))
    # a non-zero fee on dust still costs at least one raw unit
    row = one(run([kamino(1_000, flash_loan_fee_sf=1)]), "T-1")
    assert row["flash"]["fee_raw"] == 1 and D(row["cost_breakdown_bp"]["flash_fee_bp"]) == D("10")


def test_kamino_fee_scales_with_the_borrow_to_notional_ratio():
    amount = 2_000_000_000
    sf = 2**60 // 10_000 * 3
    protocol = max(1, -(-amount * sf // 2**60))
    row = one(run([mk(notional_usd="1000", costs={"flash": {
        "lender": "kamino", "amount_raw": amount, "flash_loan_fee_sf": sf, "borrow_usd": "2000"}})]), "T-1")
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == ceil6(Fraction(protocol * 10_000 * 2000, amount * 1000))


def test_marginfi_v2_verified_is_the_only_zero_bp_lender():
    zero = one(run([mk(costs={"flash": {"lender": "marginfi_v2", "verified": True}})]), "T-1")
    assert D(zero["cost_breakdown_bp"]["flash_fee_bp"]) == 0 and zero["flash"]["source"] == "MARGINFI_V2_VERIFIED"
    assert not zero["active_vetoes"] and not zero["warnings"]
    assert D(zero["net_edge_bp"]) == D("100") - D("5")  # only the 5 % hair-cut
    unverified = one(run([mk(costs={"flash": {"lender": "marginfi_v2"}})]), "T-1")
    assert D(unverified["cost_breakdown_bp"]["flash_fee_bp"]) == 1  # floored, never free
    assert unverified["warnings"] == ["MARGINFI_V2_UNVERIFIED_FEE_FLOORED"]
    # the same loan on Kamino is never 0 bp
    kam = one(run([kamino(1_000_000_000, flash_loan_fee_sf=2**60 // 10_000)]), "T-1")
    assert D(kam["cost_breakdown_bp"]["flash_fee_bp"]) > 0
    assert D(zero["net_edge_bp"]) > D(kam["net_edge_bp"])


@pytest.mark.parametrize("flash", [
    {"flash_loan_fee_sf": 0},
    {"claimed_fee_bp": "0"},
    {"claimed_fee_bp": "0", "flash_loan_fee_sf": 0},
])
def test_kamino_zero_fee_is_rejected_floored_and_vetoed(flash):
    amount = 1_234_567_891
    row = one(run([kamino(amount, **flash)]), "T-1")
    assumed = max(1, math.ceil(Fraction(amount) * 1 / 10_000))
    assert row["active_vetoes"] == ["KAMINO_ZERO_FEE_UNVERIFIED"]
    assert row["posture"] == "VETOED" and row["rank"] is None and row["flash"]["source"] == "ZERO_FEE_REJECTED_ASSUMED_BP"
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == ceil6(Fraction(assumed * 10_000, amount)) >= 1


def test_kamino_undecoded_fee_assumes_one_bp_and_a_higher_claim_wins():
    row = one(run([kamino(1_000_000_000)]), "T-1")
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == 1 and not row["active_vetoes"]
    assert row["warnings"] == ["KAMINO_FEE_UNDECODED_ASSUMED_1BP"]
    row = one(run([kamino(1_000_000_000, claimed_fee_bp="2.5")]), "T-1")
    assert D(row["cost_breakdown_bp"]["flash_fee_bp"]) == D("2.5") and not row["active_vetoes"]
    # a decoded reserve fee beats a low claim without any zero-fee veto
    row = one(run([kamino(1_000_000_000, claimed_fee_bp="0", flash_loan_fee_sf=2**60 // 1000)]), "T-1")
    assert not row["active_vetoes"] and D(row["cost_breakdown_bp"]["flash_fee_bp"]) > 1


@pytest.mark.parametrize("flash, code", [
    ({"flash_loan_fee_sf": 2**64 - 1, "amount_raw": 10**9}, "KAMINO_FLASH_LOANS_DISABLED"),
    ({"flash_loan_fee_sf": 2**60 + 1, "amount_raw": 10**9}, "KAMINO_FEE_SF_OUT_OF_RANGE"),
    ({"flash_loan_fee_sf": 5}, "INVALID_INT"),  # amount_raw missing
    ({"amount_raw": 0}, "OUT_OF_RANGE"),
    ({"amount_raw": 10**9, "claimed_fee_bp": "501"}, "OUT_OF_RANGE"),
    ({"amount_raw": 10**9, "referral_fee_bps": 10_001}, "OUT_OF_RANGE"),
    ({"amount_raw": 10**9, "flash_loan_fee_sf": True}, "INVALID_INT"),
    ({"amount_raw": 10**9, "unexpected": 1}, "UNKNOWN_FIELD"),
])
def test_kamino_malformed_flash_inputs_are_rejected(flash, code):
    snap = run([mk(costs={"flash": {"lender": "kamino", **flash}})])
    assert snap["opportunities"] == [] and codes(snap) == [code]


def test_other_lenders_must_state_their_fee_and_unknown_lenders_are_refused():
    assert codes(run([mk(costs={"flash": {"lender": "aave"}})])) == ["FLASH_FEE_REQUIRED"]
    assert codes(run([mk(costs={"flash": {"lender": "mystery"}})])) == ["UNKNOWN_FLASH_LENDER"]
    assert codes(run([mk(costs={"flash": {"lender": "marginfi"}})])) == ["UNKNOWN_FLASH_LENDER"]  # V2 or nothing
    row = one(run([mk(costs={"flash": {"lender": "balancer", "claimed_fee_bp": "0"}})]), "T-1")
    assert row["flash"]["source"] == "CLAIMED_BP" and D(row["cost_breakdown_bp"]["flash_fee_bp"]) == 0


# ---------------------------------------------------------------------------------------------
# Drift: always hard-vetoed
# ---------------------------------------------------------------------------------------------
DRIFT_VARIANTS = [
    {"venue": "drift"}, {"venue": "Drift"}, {"venue": "drift_v2"}, {"venue": "Drift-V2"}, {"venue": "driftv2"},
    {"protocol": "drift_protocol"}, {"provider": "drift"}, {"program_id": R.DRIFT_PROGRAM_ID},
    {"venue": R.DRIFT_PROGRAM_ID},
    {"route": [{"venue": "orca_whirlpool"}, {"venue": "drift_v2"}]},
    {"route": [{"program_id": R.DRIFT_PROGRAM_ID}]},
    {"route": [{"dex": "Drift"}]},
    {"costs": {"flash": {"lender": "drift_v2", "claimed_fee_bp": "0"}}},
    {"costs": {"flash": {"lender": "drift"}}},
]


@pytest.mark.parametrize("variant", DRIFT_VARIANTS, ids=[json.dumps(v)[:60] for v in DRIFT_VARIANTS])
def test_drift_is_always_vetoed_with_no_rank_even_with_a_perfect_edge(variant):
    snap = run([mk(gross_edge_bp="5000", confidence="1", **variant)], ctx())
    row = one(snap, "T-1")
    assert row["posture"] == "VETOED" and row["rank"] is None and row["net_edge_rank"] is None
    assert "DRIFT_HARD_BLOCKED" in row["active_vetoes"] and row["drift_blocked"] is True
    assert row["actionable"] is False and D(row["risk_adjusted_score"]) == 0 and D(row["expected_net_usd"]) == 0
    assert snap["summary"]["drift_executable_count"] == 0 and snap["invariants"]["drift_executable_count"] == 0
    assert snap["summary"]["drift_blocked_count"] == 1 and snap["summary"]["drift_candidates_seen"] == 1
    assert snap["summary"]["ranked_count"] == 0 and snap["summary"]["top_opportunity_id"] is None
    assert R.DRIFT_PROGRAM_ID not in json.dumps(snap)  # never echoed to viewers


def test_the_drift_program_id_is_a_venue_only_value_and_is_renamed_on_output():
    row = one(run([mk(venue=R.DRIFT_PROGRAM_ID)]), "T-1")
    assert row["venue"] == "drift_v2" and row["posture"] == "VETOED"
    for field in ("opportunity_id", "asset"):  # never a valid label for anything that is emitted
        snap = run([mk(**{field: R.DRIFT_PROGRAM_ID})])
        assert snap["opportunities"] == [] and snap["rejected"][0]["code"] == "INVALID_IDENTIFIER"
        assert snap["rejected"][0]["drift_detected"] is True and R.DRIFT_PROGRAM_ID not in json.dumps(snap)
    with pytest.raises(R.RadarInvariantError):
        R._assert_viewer_safe({"venue": R.DRIFT_PROGRAM_ID})


def test_drift_precedence_and_near_misses():
    # Drift wins over a closed family and over every confirming coupling
    row = one(run([mk(family="roc_reset", venue="drift")]), "T-1")
    assert row["posture"] == "VETOED" and "DRIFT_HARD_BLOCKED" in row["active_vetoes"]
    # a name that merely contains the letters is not Drift
    assert one(run([mk(venue="driftwood_dex")]), "T-1")["drift_blocked"] is False
    assert one(run([mk(venue="drifter")]), "T-1")["posture"] == "ACTIONABLE_SHADOW"


def test_a_malformed_drift_candidate_is_rejected_but_still_counted_and_never_executable():
    snap = run([mk("T-D1", venue="drift_v2", gross_edge_bp="NaN"), mk("T-D2", family="drift_liquidation"),
                mk("T-D3", program_id=R.DRIFT_PROGRAM_ID, notional_usd="-1")])
    assert snap["opportunities"] == [] and snap["summary"]["drift_candidates_seen"] == 3
    assert all(r["drift_detected"] for r in snap["rejected"]) and snap["summary"]["drift_executable_count"] == 0


def test_sample_drift_row_is_vetoed_and_the_executable_count_is_zero(sample):
    row = one(sample, "X-DRIFT-V2-HUGE")
    assert row["posture"] == "VETOED" and row["rank"] is None and D(row["net_edge_bp"]) > 8000
    assert sample["summary"]["drift_executable_count"] == 0 and sample["summary"]["drift_blocked_count"] == 1
    assert R.DRIFT_PROGRAM_ID not in json.dumps(sample)


def test_invariant_guard_refuses_a_snapshot_that_ranks_drift_or_closed_or_kamino_zero():
    base = one(run([mk(venue="drift")]), "T-1")
    good = {**base, "net_edge_bp": D(base["net_edge_bp"]), "flash": {"lender": "none", "fee_bp": D(0)}}
    R._assert_invariants([good])  # a vetoed Drift row is fine
    for bad in (
        {**good, "rank": 1},
        {**good, "actionable": True},
        {**good, "posture": "ACTIONABLE_SHADOW"},
        {**good, "drift_blocked": False, "family": "roc_reset", "posture": "ACTIONABLE_SHADOW", "rank": 1,
         "active_vetoes": [], "net_edge_bp": D(5)},
        {**good, "drift_blocked": False, "rank": 1, "posture": "ACTIONABLE_SHADOW", "active_vetoes": [],
         "net_edge_bp": D(5), "flash": {"lender": "kamino", "fee_bp": D(0)}},
        {**good, "drift_blocked": False, "rank": 1, "posture": "ACTIONABLE_SHADOW", "active_vetoes": ["X"],
         "net_edge_bp": D(5)},
        {**good, "live_order_capable": True},
    ):
        with pytest.raises(R.RadarInvariantError):
            R._assert_invariants([bad])


# ---------------------------------------------------------------------------------------------
# closed failed families
# ---------------------------------------------------------------------------------------------
CLOSED_VARIANTS = list(R.CLOSED_FAILED_FAMILIES) + [
    "ROC_RESET", "roc-reset", "Buy The Breakers", "hour_season_v2", "lead_lag_maker_only", "xyz-mom-5d", "StopGrid",
]


@pytest.mark.parametrize("family", CLOSED_VARIANTS)
def test_closed_failed_families_are_never_actionable(family):
    snap = run([mk(family=family, gross_edge_bp="900", confidence="1"), mk("T-GOOD", gross_edge_bp="10")])
    row = one(snap, "T-1")
    assert row["posture"] == "CLOSED_FAILED_SAVED_MONEY" and row["rank"] is None and row["actionable"] is False
    assert row["family"] in R.CLOSED_FAILED_FAMILIES and D(row["risk_adjusted_score"]) == 0
    assert snap["summary"]["ranked_count"] == 1 and snap["summary"]["top_opportunity_id"] == "T-GOOD"
    assert snap["summary"]["closed_failed_suppressed_count"] == 1 and snap["invariants"]["closed_actionable_count"] == 0


def test_closed_families_stay_closed_when_every_coupling_confirms_and_a_family_lookalike_is_unknown():
    decisions = {cid: decision("SOL") for cid in R.ALL_COUPLING_IDS}
    row = one(run([mk(family="roc_reset", asset="SOL")], ctx(decisions)), "T-1")
    assert row["posture"] == "CLOSED_FAILED_SAVED_MONEY" and row["rank"] is None
    assert codes(run([mk(family="s3_hour_season")])) == ["UNKNOWN_FAMILY"]  # not a prefix match, so refused
    assert codes(run([mk(family="not_a_family")])) == ["UNKNOWN_FAMILY"]


# ---------------------------------------------------------------------------------------------
# couplings: confirmations, boost, vetoes
# ---------------------------------------------------------------------------------------------
def test_confirming_couplings_are_labelled_and_boost_the_score_exactly():
    decisions = {"C02_ROC_RESET_X_CARRY": decision("SOL", conviction="0.7"),
                 "C09_RATE_X_CARRY": decision("carry_sameday", conviction="0.8", direction="LONG")}
    row = one(run([mk(family="CARRY_BINANCE_RANKED", asset="SOL", direction="LONG", confidence="0.6")],
                  ctx(decisions)), "T-1")
    assert row["confirming_couplings"] == ["R1 x Carry", "ROC x Carry"]
    boost = D(1) + D("0.10") * D("0.7") + D("0.10") * D("0.8")
    assert D(row["coupling_boost"]) == boost == D("1.15")
    assert D(row["risk_adjusted_score"]) == (D(row["net_edge_bp"]) * D("0.6") * boost).quantize(D("0.000001"))
    plain = one(run([mk(family="CARRY_BINANCE_RANKED", asset="SOL", direction="LONG", confidence="0.6")], ctx()),
                "T-1")
    assert D(plain["coupling_boost"]) == 1 and D(row["risk_adjusted_score"]) > D(plain["risk_adjusted_score"])
    assert D(row["net_edge_bp"]) == D(plain["net_edge_bp"])  # a coupling changes rank, never the cost model


def test_the_boost_is_capped():
    decisions = {"C01_SHIELD_X_PERPS": decision("X", direction="SHORT", conviction="1"),
                 "C12_G2_X_M5_HIGH_CONVICTION_SHORT": decision("X", direction="SHORT", conviction="1")}
    row = one(run([mk(family="M5_SHORT_THE_ROT", asset="X", direction="SHORT")], ctx(decisions)), "T-1")
    assert row["confirming_couplings"] == ["G2 x M5", "Shield x Perps"] and D(row["coupling_boost"]) == D("1.2")
    many = {cid: decision("X", direction="SHORT", conviction="1") for cid in
            ("C01_SHIELD_X_PERPS", "C12_G2_X_M5_HIGH_CONVICTION_SHORT")}
    assert D(one(run([mk(family="M10_UNLOCK_SHORT", asset="X", direction="SHORT")], ctx(many)), "T-1")
             ["coupling_boost"]) == D("1.2")
    assert R.COUPLING_MAX_BOOST == D("0.30")


def test_the_named_couplings_from_the_master_strategy_confirm_their_rows(sample):
    expected = {
        "D-MEME-M5-ROT": "G2 x M5", "D-GT-G2-UNLOCKMEME": "G2 x M5", "D-RATE-R2-USD": "R1 x Carry",
        "D-CARRY-SOL": "R1 x Carry", "D-LIQ-O2-ETH": "O2 x Cascade", "D-GT-G1-NVDA": "G1 x S1",
        "D-SESS-S1-MT5-NVDA": "G1 x S1", "D-LIQ-O1-POPCAT": "O1 x Meme", "B-SOL-KAMINO-LIQ": "O1 x Meme",
        "D-TREND-BAYES-BTC": "S3 x ROC", "D-TREND-BAYES-SOL": "Whale x ROC", "D-MEME-M5-KIMCHI": "Shield x Perps",
        "D-WX-I2-NG": "Weather x Energy", "D-FLOW-DEPEG-USDE": "Distress x Carry",
        "D-MEME-M1-CLEAN": "Shield x M1 x M3", "B-MEME-JITO-SNIPE": "Shield x M1 x M3",
        "D-FLOW-TWAP-NVDA": "TWAP x Fade",
    }
    for oid, label in expected.items():
        assert label in one(sample, oid)["confirming_couplings"], oid
    assert all(D(r["coupling_boost"]) >= 1 for r in sample["opportunities"])


def test_coupling_vetoes_block_only_the_targeted_rows(sample):
    assert one(sample, "D-FADE-ETH-VETOED")["active_vetoes"] == ["O2_CASCADE_VETO"]
    assert one(sample, "D-FADE-NVDA-VETOED")["active_vetoes"] == ["TWAP_CONFLICT"]
    assert one(sample, "D-MEME-M3-BLACKLISTED")["active_vetoes"] == ["M2_FACTORY_BLACKLIST"]
    assert one(sample, "D-FADE-TSLA-CLEAN")["posture"] == "ACTIONABLE_SHADOW"  # other assets are untouched
    for oid in ("D-FADE-ETH-VETOED", "D-FADE-NVDA-VETOED", "D-MEME-M3-BLACKLISTED"):
        row = one(sample, oid)
        assert row["posture"] == "VETOED" and row["rank"] is None and D(row["risk_adjusted_score"]) == 0
    # the C11/C04 events confirm the rows that trade WITH the cascade / TWAP
    assert "O2 x Cascade" in one(sample, "D-LIQ-O2-ETH")["confirming_couplings"]
    assert "TWAP x Fade" in one(sample, "D-FLOW-TWAP-NVDA")["confirming_couplings"]


def test_c14_meme_collapse_exits_meme_longs_and_confirms_the_liquidators():
    decisions = {"C14_O1_X_MEME_COLLAPSE_LIQ": decision("POPCAT", veto=True, direction="EXIT", conviction="1")}
    snap = run([mk("T-M1", family="M1_BLOCK0_SNIPER", asset="POPCAT"),
                mk("T-M5", family="M5_SHORT_THE_ROT", asset="POPCAT", direction="SHORT"),
                mk("T-O1", family="O1_LIQUIDATOR", asset="POPCAT"),
                mk("T-OTHER", family="M1_BLOCK0_SNIPER", asset="WIF")], ctx(decisions))
    assert one(snap, "T-M1")["active_vetoes"] == ["MEME_COLLAPSE_EXIT"]
    assert one(snap, "T-M5")["posture"] == "ACTIONABLE_SHADOW" and one(snap, "T-OTHER")["posture"] == "ACTIONABLE_SHADOW"
    assert one(snap, "T-O1")["confirming_couplings"] == ["O1 x Meme"]


def test_a_directionally_opposed_decision_does_not_confirm_and_asset_scope_is_exact():
    decisions = {"C02_ROC_RESET_X_CARRY": decision("SOL", direction="LONG")}
    short = one(run([mk(family="CARRY_BINANCE_RANKED", asset="SOL", direction="SHORT")], ctx(decisions)), "T-1")
    assert short["confirming_couplings"] == []
    other = one(run([mk(family="CARRY_BINANCE_RANKED", asset="ETH", direction="LONG")], ctx(decisions)), "T-1")
    assert other["confirming_couplings"] == []
    same = one(run([mk(family="CARRY_BINANCE_RANKED", asset="sol", direction="LONG")], ctx(decisions)), "T-1")
    assert same["confirming_couplings"] == ["ROC x Carry"]  # symbol match is case-insensitive


def test_stale_confirmations_are_ignored_but_stale_vetoes_still_block():
    old = NOW - R.COUPLING_MAX_AGE_MS - 1
    decisions = {"C02_ROC_RESET_X_CARRY": decision("SOL", ts=old),
                 "C11_O2_CASCADE_VETO_X_FADE": decision("ETH", veto=True, direction="VETO", ts=old)}
    snap = run([mk("T-C", family="CARRY_BINANCE_RANKED", asset="SOL", direction="LONG"),
                mk("T-F", family="WEEKEND_FADE", asset="ETH", direction="LONG")], ctx(decisions))
    assert one(snap, "T-C")["confirming_couplings"] == []
    assert one(snap, "T-F")["active_vetoes"] == ["O2_CASCADE_VETO"]
    assert all(c["stale"] for c in snap["couplings"] if c["status"] != "NOT_EVALUATED")


def test_real_couplings_engine_snapshot_is_accepted_end_to_end():
    from apex import master_couplings_engine as engine

    snapshot = engine.evaluate_all_couplings(engine.build_offline_sample_inputs(NOW), decision_ts_ms=NOW)
    snap = run(R.sample_radar_candidates(NOW), {"couplings": snapshot})
    assert [c["coupling_id"] for c in snap["couplings"]] == list(R.ALL_COUPLING_IDS)
    assert all(c["status"] != "NOT_EVALUATED" for c in snap["couplings"])
    assert one(snap, "D-FADE-ETH-VETOED")["active_vetoes"] == ["O2_CASCADE_VETO"]
    assert one(snap, "D-MEME-M3-BLACKLISTED")["active_vetoes"] == ["M2_FACTORY_BLACKLIST"]
    assert "G2 x M5" in one(snap, "D-MEME-M5-ROT")["confirming_couplings"]
    assert "O1 x Meme" in one(snap, "D-LIQ-O1-POPCAT")["confirming_couplings"]
    assert snap["summary"]["drift_executable_count"] == 0 and R.verify_unified_opportunity_radar(snap)


# ---------------------------------------------------------------------------------------------
# other vetoes: R1 box stress, O4, insolvent depeg, stale telemetry
# ---------------------------------------------------------------------------------------------
def borrow_row(**kw):
    return mk("T-B", family="R2_USD_BOX_RATE_ARB", asset="USD", confidence="1", gross_edge_bp="100", **kw)


@pytest.mark.parametrize("bp, regime, mult", [("0", "NORMAL", "1"), ("59.99", "NORMAL", "1"), ("60", "ELEVATED", "0.75"),
                                              ("100", "STRESS", "0.5"), ("129.99", "STRESS", "0.5")])
def test_box_stress_scales_borrow_funded_rows(bp, regime, mult):
    snap = run([borrow_row(), mk("T-N", gross_edge_bp="100", confidence="1")],
               {"box_stress_bp": bp, "box_stress_obs_ts_ms": NOW - 5})
    assert snap["params"]["box_stress_regime"] == regime and D(snap["params"]["box_stress_multiplier"]) == D(mult)
    borrow, plain = one(snap, "T-B"), one(snap, "T-N")
    assert D(borrow["risk_adjusted_score"]) == D(borrow["net_edge_bp"]) * D(mult) and not borrow["active_vetoes"]
    assert D(plain["risk_adjusted_score"]) == D(plain["net_edge_bp"])  # non-borrowing rows are unaffected


@pytest.mark.parametrize("context", [
    {"box_stress_bp": "130", "box_stress_obs_ts_ms": NOW - 5},
    {"box_stress_bp": "400", "box_stress_obs_ts_ms": NOW - 5},
    None,  # no risk signal at all: fail closed
    {"o4_vetoed_assets": []},
    {"box_stress_bp": "5", "box_stress_obs_ts_ms": NOW - R.BOX_STRESS_MAX_AGE_MS - 1},  # stale signal
    {"couplings": {"decisions": {"C10_BOX_STRESS_X_ALL": decision("ALL", mult="0.1")}}},  # C10 deep cut
    {"couplings": {"decisions": {"C10_BOX_STRESS_X_ALL": decision("ALL", ts=NOW - R.COUPLING_MAX_AGE_MS - 1,
                                                                   active=False, mult="1")}}},  # stale C10
    {"box_stress_bp": "5", "box_stress_obs_ts_ms": NOW - 5,
     "couplings": {"decisions": {"C10_BOX_STRESS_X_ALL": decision("ALL", mult="0.2")}}},  # the worse signal wins
])
def test_box_stress_crisis_unknown_or_stale_vetoes_borrow_rows_only(context):
    snap = run([borrow_row(), mk("T-N"), mk("T-F", family="H7_BASIS_CONVERGENCE", requires_borrow=True)], context)
    assert one(snap, "T-B")["active_vetoes"] == ["R1_BOX_STRESS"] and one(snap, "T-B")["rank"] is None
    assert one(snap, "T-F")["active_vetoes"] == ["R1_BOX_STRESS"]  # requires_borrow can only be raised, never waived
    assert one(snap, "T-N")["posture"] == "ACTIONABLE_SHADOW"
    assert snap["summary"]["veto_counts"]["R1_BOX_STRESS"] == 2


def test_requires_borrow_cannot_be_waived_for_a_borrow_family():
    snap = run([borrow_row(requires_borrow=False)], None)
    assert one(snap, "T-B")["requires_borrow"] is True and one(snap, "T-B")["active_vetoes"] == ["R1_BOX_STRESS"]


def test_o4_self_defence_blocks_only_holding_rows_on_the_listed_assets():
    context = ctx(None, o4_vetoed_assets=["JELLYX", "jellyy"])
    snap = run([mk("T-HOLD", family="O4_MANIPULATION_FADE", asset="JELLYX"),
                mk("T-HOLD2", family="M5_SHORT_THE_ROT", asset="JELLYY"),
                mk("T-ATOMIC", family="SOL_JITO_CLMM_DLMM", asset="JELLYX"),
                mk("T-ATOMIC-HOLD", family="SOL_JITO_CLMM_DLMM", asset="JELLYX", hold_required=True),
                mk("T-OTHER", family="O4_MANIPULATION_FADE", asset="SOL")], context)
    assert one(snap, "T-HOLD")["active_vetoes"] == ["O4_SELF_DEFENCE_NO_HOLD"]
    assert one(snap, "T-HOLD2")["active_vetoes"] == ["O4_SELF_DEFENCE_NO_HOLD"]
    assert one(snap, "T-ATOMIC-HOLD")["active_vetoes"] == ["O4_SELF_DEFENCE_NO_HOLD"]
    assert one(snap, "T-ATOMIC")["posture"] == "ACTIONABLE_SHADOW" and one(snap, "T-OTHER")["posture"] == "ACTIONABLE_SHADOW"


@pytest.mark.parametrize("depeg, vetoed", [
    (None, True), ({"issuer_solvent": False, "redemption_credible": True}, True),
    ({"issuer_solvent": True, "redemption_credible": False}, True), ({"issuer_solvent": False, "redemption_credible": False}, True),
    ({"issuer_solvent": True, "redemption_credible": True}, False),
])
def test_insolvent_or_unproven_depegs_are_vetoed(depeg, vetoed):
    extra = {} if depeg is None else {"depeg": depeg}
    for family in ("STABLE_DEPEG_PSM", "DEPEG_REDEMPTION"):
        row = one(run([mk(family=family, asset="USDx", **extra)], ctx()), "T-1")
        assert (row["active_vetoes"] == ["INSOLVENT_DEPEG"]) is vetoed
        assert (row["posture"] == "VETOED") is vetoed


def test_depeg_fields_are_strict_bools():
    assert codes(run([mk(family="STABLE_DEPEG_PSM", depeg={"issuer_solvent": "yes", "redemption_credible": True})])) == ["INVALID_BOOL"]
    assert codes(run([mk(family="STABLE_DEPEG_PSM", depeg={"issuer_solvent": True, "surprise": True})])) == ["UNKNOWN_FIELD"]


def test_stale_telemetry_is_vetoed_and_the_age_limit_can_only_be_tightened():
    fast = R.FAMILY_CATALOG["SOL_JITO_CLMM_DLMM"]["max_age_ms"]
    fresh = one(run([mk(obs_ts_ms=NOW - fast)]), "T-1")
    stale = one(run([mk(obs_ts_ms=NOW - fast - 1)]), "T-1")
    assert fresh["posture"] == "ACTIONABLE_SHADOW" and stale["active_vetoes"] == ["STALE_TELEMETRY"]
    assert stale["posture"] == "VETOED" and stale["age_ms"] == fast + 1
    tight = one(run([mk(obs_ts_ms=NOW - 500, max_age_ms=100)]), "T-1")
    assert tight["active_vetoes"] == ["STALE_TELEMETRY"] and tight["max_age_ms"] == 100
    assert codes(run([mk(max_age_ms=fast + 1)])) == ["OUT_OF_RANGE"]  # cannot be loosened
    assert codes(run([mk(max_age_ms=0)])) == ["OUT_OF_RANGE"]


# ---------------------------------------------------------------------------------------------
# fail closed
# ---------------------------------------------------------------------------------------------
BAD_NUMBERS = ["NaN", "nan", "Infinity", "-Infinity", "", " 1", "1e3", "0x10", "1,5", "--1", None, True, 1.5, float("nan"),
               D("NaN"), D("Infinity"), [1], {"a": 1}]


@pytest.mark.parametrize("field", ["gross_edge_bp", "notional_usd", "confidence", "p_land"])
@pytest.mark.parametrize("bad", BAD_NUMBERS, ids=[repr(b)[:20] for b in BAD_NUMBERS])
def test_non_finite_float_bool_and_malformed_numbers_are_rejected(field, bad):
    snap = run([mk(**{field: bad}), mk("T-GOOD")])
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-GOOD"]
    assert len(snap["rejected"]) == 1 and snap["rejected"][0]["code"] in {
        "INVALID_DECIMAL", "NON_FINITE_DECIMAL", "UNSUPPORTED_TYPE"}


@pytest.mark.parametrize("field, bad", [
    ("notional_usd", "0"), ("notional_usd", "-5"), ("gross_edge_bp", "10001"), ("gross_edge_bp", "-10001"),
    ("confidence", "1.01"), ("confidence", "-0.1"), ("p_land", "2"), ("slippage_haircut_frac", "0.51"),
    ("notional_usd", str(10**13)), ("gross_edge_bp", "1.1234567890123456789"),
])
def test_out_of_range_numbers_are_rejected(field, bad):
    snap = run([mk(**{field: bad})])
    assert snap["opportunities"] == [] and snap["rejected"][0]["code"] in {
        "OUT_OF_RANGE", "DECIMAL_OUT_OF_RANGE", "INVALID_DECIMAL"}  # the last: more than 18 fractional digits


def test_negative_or_non_finite_cost_inputs_are_rejected():
    for costs in ({"dex_fee_bp": "-1"}, {"slippage_bp": "NaN"}, {"funding_drag_bp": 1.0}, {"other_fixed_usd": "-3"},
                  {"dex_fee_bp": "10001"}, {"jito": {"floor_lamports": -1, "sol_usd": "150"}},
                  {"jito": {"floor_lamports": 1, "sol_usd": "0"}}, {"evm_gas": {"gas_units": 1.5, "base_fee_gwei": "1",
                                                                              "native_usd": "1"}},
                  {"bogus": 1}):
        snap = run([mk(costs=costs)])
        assert snap["opportunities"] == [] and len(snap["rejected"]) == 1, costs


def test_future_observations_are_rejected_not_vetoed():
    snap = run([mk("T-F", obs_ts_ms=NOW + 1), mk("T-OK", obs_ts_ms=NOW)])
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-OK"]
    assert snap["rejected"] == [{"opportunity_id": "T-F", "family": "SOL_JITO_CLMM_DLMM", "code": "FUTURE_OBSERVATION",
                                 "drift_detected": False}]


def test_structural_rejections_and_duplicate_ids():
    snap = run([mk("T-DUP"), mk("T-DUP", venue="other_dex"), mk("T-OK"), "not-an-object", None, 7,
                mk("T-UNK", surprise=1), mk("T-NOFAM", family=None), mk("T-DIR", direction="SIDEWAYS"),
                mk("T-ROUTE", route="orca"), mk("T-ROUTE2", route=[{"venue": "a", "bogus": "b"}]),
                mk("T-BORROW", requires_borrow="yes"), mk("T-LONG", asset="a_" * 33)])
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-OK"]
    by_id = {(r["opportunity_id"], r["code"]) for r in snap["rejected"]}
    assert ("T-DUP", "DUPLICATE_OPPORTUNITY_ID") in by_id  # both copies are refused, input order cannot pick one
    assert sum(1 for r in snap["rejected"] if r["code"] == "DUPLICATE_OPPORTUNITY_ID") == 2
    assert ("T-UNK", "UNKNOWN_FIELD") in by_id and ("T-NOFAM", "UNKNOWN_FAMILY") in by_id
    assert ("T-DIR", "INVALID_ENUM") in by_id and ("T-ROUTE", "INVALID_ROUTE") in by_id
    assert ("T-ROUTE2", "UNKNOWN_FIELD") in by_id and ("T-BORROW", "INVALID_BOOL") in by_id
    assert ("T-LONG", "INVALID_IDENTIFIER") in by_id
    assert sum(1 for r in snap["rejected"] if r["code"] == "CANDIDATE_NOT_OBJECT") == 3
    assert snap["summary"]["rejected_count"] == len(snap["rejected"]) == 13 - 1


@pytest.mark.parametrize("now", [0, -1, True, 1.5, "1", None, R._MAX_EPOCH_MS + 1])
def test_invalid_clock_raises(now):
    with pytest.raises(R.RadarValidationError):
        R.build_unified_opportunity_radar([], now_ms=now)


def test_invalid_top_level_arguments_raise():
    for bad in ("abc", {"a": 1}, 5, None):
        with pytest.raises(R.RadarValidationError):
            run(bad)
    with pytest.raises(R.RadarValidationError):
        run([mk()] * (R.MAX_CANDIDATES + 1))
    for bad in ("-1", "NaN", 10_001, True):
        with pytest.raises(R.RadarValidationError):
            run([], min_net_edge_bp=bad)


@pytest.mark.parametrize("context", [
    "text", {"surprise": 1}, {"couplings": "x"}, {"couplings": {}}, {"couplings": {"decisions": []}},
    {"couplings": {"decisions": {"C99_NOPE": decision("X")}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": "x"}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": decision("X", ts=NOW + 1)}}},  # future decision
    {"couplings": {"decision_ts_ms": NOW + 1, "decisions": {}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": decision("X") | {"active": "yes"}}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": decision("X") | {"conviction": "NaN"}}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": decision("X") | {"conviction": "1.5"}}}},
    {"couplings": {"decisions": {"C01_SHIELD_X_PERPS": decision("") }}},
    {"box_stress_bp": "NaN", "box_stress_obs_ts_ms": NOW},
    {"box_stress_bp": "5"},  # reading without a timestamp
    {"box_stress_bp": "5", "box_stress_obs_ts_ms": NOW + 1},  # future reading
    {"box_stress_obs_ts_ms": NOW},
    {"o4_vetoed_assets": "JELLYX"}, {"o4_vetoed_assets": [1]},
])
def test_malformed_or_future_context_fails_closed(context):
    with pytest.raises(R.RadarValidationError):
        run([mk()], context)


# ---------------------------------------------------------------------------------------------
# zero-trust viewer safety
# ---------------------------------------------------------------------------------------------
def _secret_samples():
    key64 = "0x" + "cd" * 32
    return {
        "https_rpc": ("https://" + "rpc.node.example" + "/v1/abc", "URL_REJECTED"),
        "wss_rpc": ("wss://" + "stream.node.example", "URL_REJECTED"),
        "bare_host": ("www." + "node-provider" + ".com", "URL_REJECTED"),
        "api_key_query": ("x?api" + "-key=" + "Zz9Yy8Xx7Ww6", "URL_REJECTED"),
        "api_key_assign": ("api" + "_key=" + "Zz9Yy8Xx7Ww6", "CREDENTIAL_REJECTED"),
        "bearer": ("Bearer " + "Q" * 24, "CREDENTIAL_REJECTED"),
        "pem": ("-----BEGIN " + "PRIVATE KEY-----", "CREDENTIAL_REJECTED"),
        "sk_token": ("sk-" + "a1B2" * 6, "CREDENTIAL_REJECTED"),
        "aws": ("AKIA" + "Q" * 16, "CREDENTIAL_REJECTED"),
        "evm_address": ("0x" + "ab" * 20, "HEX_SECRET_REJECTED"),
        "evm_private_key": (key64, "HEX_SECRET_REJECTED"),
        "bare_hex_key": ("ef" * 32, "HEX_SECRET_REJECTED"),
        "base58_address": ("4Nz8" * 11, "BASE58_SECRET_REJECTED"),
        "base58_secret": ("5Kd4" * 22, "BASE58_SECRET_REJECTED"),
        "windows_path": ("C:" + "\\Users\\someone\\keys\\id.json", "PRIVATE_PATH_REJECTED"),
        "state_path": ("state/" + "mainnet/ARMED", "PRIVATE_PATH_REJECTED"),
        "home_path": ("/home/" + "someone/.ssh/id", "PRIVATE_PATH_REJECTED"),
        "env_file": (".en" + "v", "PRIVATE_PATH_REJECTED"),
    }


@pytest.mark.parametrize("name", sorted(_secret_samples()))
@pytest.mark.parametrize("where", ["asset", "venue", "route", "opportunity_id", "protocol"])
def test_urls_keys_wallets_and_private_paths_are_rejected_and_never_echoed(name, where):
    secret, code = _secret_samples()[name]
    if where == "route":
        bad = mk("T-BAD", route=[{"venue": secret}])
    else:
        bad = mk("T-BAD", **{where: secret})
    snap = run([bad, mk("T-GOOD")], ctx())
    assert [r["opportunity_id"] for r in snap["opportunities"]] == ["T-GOOD"]
    assert len(snap["rejected"]) == 1 and snap["rejected"][0]["code"] in {code, "INVALID_IDENTIFIER"}
    assert snap["rejected"][0]["code"] == code  # classified precisely, from the raw text
    dumped = json.dumps(snap)
    assert secret not in dumped and secret.lower() not in dumped.lower()
    if where == "opportunity_id":
        assert snap["rejected"][0]["opportunity_id"] is None


def test_forbidden_keys_are_rejected_outright():
    for key in ("api_key", "private_key", "mnemonic", "rpc_url", "wallet", "address", "token", "password", "url"):
        snap = run([mk(**{key: "x"})])
        assert snap["opportunities"] == [] and snap["rejected"][0]["code"] == "FORBIDDEN_KEY_REJECTED", key


CONTEXT_DETECTABLE = [n for n in sorted(_secret_samples()) if n not in ("bare_hex_key", "base58_address", "base58_secret")]


@pytest.mark.parametrize("name", CONTEXT_DETECTABLE)
def test_secrets_in_the_context_fail_the_whole_build(name):
    secret, code = _secret_samples()[name]
    for context in ({**FAST_OK, "o4_vetoed_assets": [secret]},
                    ctx({"C01_SHIELD_X_PERPS": decision(secret)})):
        with pytest.raises(R.RadarValidationError) as err:
            run([mk()], context)
        assert err.value.code == code and secret not in str(err.value)


def test_the_emitted_snapshot_contains_no_unsafe_text_and_no_floats(sample):
    stack = [sample]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                assert R._unsafe_code(key, strict=True) is None
                if key != "snapshot_sha256":
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str):
            assert R._unsafe_code(node, strict=True) is None, node
        else:
            assert not isinstance(node, float) and not isinstance(node, D)
    assert not any(isinstance(x, float) for x in walk(sample))


def test_rejected_rows_never_carry_raw_input_text():
    secret = "https://" + "rpc.node.example" + "/v1/abc"
    snap = run([mk("T-BAD", venue=secret, family="roc_reset")])
    assert set(snap["rejected"][0]) == {"opportunity_id", "family", "code", "drift_detected"}
    assert snap["rejected"][0]["family"] == "roc_reset" and secret not in json.dumps(snap)


# ---------------------------------------------------------------------------------------------
# determinism, hashing, causality, CLI
# ---------------------------------------------------------------------------------------------
def test_snapshot_is_deterministic_json_stable_and_tamper_evident():
    first, second = R.sample_unified_opportunity_radar(NOW), R.sample_unified_opportunity_radar(NOW)
    assert first == second and first["snapshot_sha256"] == second["snapshot_sha256"]
    assert R.verify_unified_opportunity_radar(first)
    assert R.verify_unified_opportunity_radar(json.loads(json.dumps(first)))  # survives a JSON round trip
    assert R.verify_unified_opportunity_radar(json.loads(R.canonical_json(first)))
    assert R.sample_unified_opportunity_radar(NOW + 60_000)["snapshot_sha256"] != first["snapshot_sha256"]

    def tampered(mutate):
        doc = json.loads(json.dumps(first))
        mutate(doc)
        return R.verify_unified_opportunity_radar(doc)

    assert not tampered(lambda d: d["opportunities"][0].__setitem__("rank", 2))
    assert not tampered(lambda d: d["summary"].__setitem__("drift_executable_count", 1))
    assert not tampered(lambda d: d.__setitem__("live_order_capable", True))
    assert not tampered(lambda d: d.__setitem__("schema", "other"))
    assert not tampered(lambda d: d.pop("snapshot_sha256"))
    assert not R.verify_unified_opportunity_radar({})
    assert not R.verify_unified_opportunity_radar("x")  # type: ignore[arg-type]
    # a forged hash over a Drift-executable body is still refused by the invariant check
    doc = json.loads(json.dumps(first))
    doc["summary"]["drift_executable_count"] = 1
    doc["invariants"]["drift_executable_count"] = 1
    doc.pop("snapshot_sha256")
    assert not R.verify_unified_opportunity_radar(doc | {"snapshot_sha256": R.canonical_sha256(doc)})


def test_prefix_sha256_causality_proof_on_the_sample_timeline():
    frames = R.sample_radar_frames(NOW, count=5)
    proof = R.prove_radar_causality(frames)
    assert proof["causal_ok"] is True and proof["suffix_perturbed"] is True
    assert proof["prefix_invariant"] and proof["future_leaks_rejected"] and proof["ranking_unchanged_by_future_leaks"]
    assert proof["drift_executable_zero_under_perturbation"] is True
    assert proof["prefix_sha256"] == proof["prefix_sha256_perturbed"] and len(proof["prefix_sha256"]) == 64
    assert proof["split_index"] == 2 and proof["total_frames"] == 5
    for split in (1, 2, 3, 4):
        assert R.prove_radar_causality(frames, split_index=split)["causal_ok"] is True
    assert R.prove_radar_causality(frames) == R.prove_radar_causality(frames)  # deterministic


def test_causality_proof_catches_a_builder_that_accepts_the_future():
    def leaky(candidates, *, now_ms, context=None, **kwargs):
        # a clock pushed forward makes "future" observations look past: exactly what a lookahead bug does
        return R.build_unified_opportunity_radar(candidates, now_ms=now_ms + 10_000_000, context=context)

    proof = R.prove_radar_causality(R.sample_radar_frames(NOW, count=4), builder=leaky)
    assert proof["causal_ok"] is False
    assert proof["future_leaks_rejected"] is False or proof["ranking_unchanged_by_future_leaks"] is False


def test_causality_proof_validates_its_timeline():
    frames = R.sample_radar_frames(NOW, count=3)
    with pytest.raises(R.RadarValidationError):
        R.prove_radar_causality(frames[:1])
    with pytest.raises(R.RadarValidationError):
        R.prove_radar_causality(list(reversed(frames)))
    for split in (0, 3, True, "1"):
        with pytest.raises(R.RadarValidationError):
            R.prove_radar_causality(frames, split_index=split)


def test_future_leaks_do_not_change_the_prefix_ranking():
    frames = R.sample_radar_frames(NOW, count=3)
    base = run(frames[0]["candidates"], frames[0]["context"], now_ms=frames[0]["now_ms"])
    leaky_frame = R._inject_future_leaks(frames[0], frames[1:])
    leaked = run(leaky_frame["candidates"], leaky_frame["context"], now_ms=frames[0]["now_ms"])
    assert R.ranking_digest(base) == R.ranking_digest(leaked)
    assert sum(1 for r in leaked["rejected"] if r["code"] == "FUTURE_OBSERVATION") == sum(
        len(f["candidates"]) for f in frames[1:])


def test_cli_prints_the_sample_and_the_causality_proof(capsys):
    assert R.main(["--sample"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["radar"]["schema"] == R.SCHEMA and R.verify_unified_opportunity_radar(out["radar"])
    assert R.main(["--prove-causality"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["causality"]["causal_ok"] is True and "radar" not in out


def test_sample_rejects_an_unusable_clock_and_builds_at_other_times():
    with pytest.raises(R.RadarValidationError):
        R.sample_unified_opportunity_radar(5)
    later = R.sample_unified_opportunity_radar(NOW + 3_600_000)
    assert later["as_of_ms"] == NOW + 3_600_000 and later["summary"]["drift_executable_count"] == 0
    assert later["summary"]["ranked_count"] == R.sample_unified_opportunity_radar(NOW)["summary"]["ranked_count"]
