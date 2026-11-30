"""Wave 36-A: the five-pattern legal atomic flash-loan engine (apex/atomic_flash_loan_engine.py)."""
from __future__ import annotations

import ast
import copy
import json
import math
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

import apex.atomic_flash_loan_engine as E
from apex import core_bridge as CB

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "apex" / "atomic_flash_loan_engine.py"
NOW = 1_764_480_000_000
E18, E9, E6 = 10 ** 18, 10 ** 9, 10 ** 6


@pytest.fixture(scope="module")
def snap():
    return E.build_snapshot(now_ms=NOW)


def fx(sid: str) -> dict:
    for r in E.default_scenarios(NOW):
        if r["scenario_id"] == sid:
            return copy.deepcopy(r)
    raise KeyError(sid)


def run(req: dict, now_ms: int = NOW) -> dict:
    d = E.evaluate(req, now_ms=now_ms)
    assert d["verdict"] in E.VERDICTS
    assert "INTERNAL_ERROR_FAIL_CLOSED" not in d["reasons"]
    return d


def by_id(snapshot: dict) -> dict:
    return {d["scenario_id"]: d for d in snapshot["decisions"]}


# ------------------------------------------------------------------------------------------------ lane and flags
def test_flags_schema_and_lane_a_boundary():
    assert E.SCHEMA == "apex.atomic_flash_loan_engine.v1"
    assert E.PAPER_SHADOW_ONLY is True and E.LIVE_ORDER_CAPABLE is False and E.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    assert not any(m.startswith("apex.live") for m in imported)
    forbidden = {"socket", "subprocess", "requests", "urllib", "http", "os", "pathlib", "web3", "eth_account", "solders"}
    assert not {m.split(".")[0] for m in imported} & forbidden
    assert {"apex.core_bridge", "apex"} & imported


def test_patterns_chains_and_registries():
    assert E.PATTERN_IDS == tuple(E.PATTERNS)
    assert set(E.CHAIN_FAMILIES) == {c["family"] for c in E.CHAINS.values()}
    assert {"ARBITRUM", "BASE", "OPTIMISM", "ETHEREUM"} <= {k for k, v in E.CHAINS.items() if v["family"] == "EVM"}
    assert E.CHAINS["HYPEREVM"]["tx_gas_cap"] == 2_700_000 == E.HYPEREVM_SMALL_BLOCK_SAFE_GAS
    assert "DRIFT" in E.HARD_BLOCKED_PROTOCOLS and not any("DRIFT" in k for k in E.LENDERS)
    assert E.LENDERS["AAVE_V3"]["fee_bps"] == 5 and E.LENDERS["MORPHO_BLUE"]["fee_bps"] == 0
    assert E.LENDERS["BALANCER_V2"]["fee_bps"] == 0 and E.LENDERS["KAMINO"]["fee_model"] == "KAMINO_RESERVE_SF"
    for name, spec in E.LENDERS.items():
        if spec["fee_bps"] == 0:
            assert spec["zero_fee_verified"], name


# ------------------------------------------------------------------------------------------------ snapshot coverage
def test_snapshot_covers_all_five_patterns_and_four_chain_families(snap):
    s = snap["summary"]
    assert s["patterns_covered"] == sorted(E.PATTERN_IDS) == s["patterns_executable"]
    assert s["chain_families_covered"] == sorted(E.CHAIN_FAMILIES) == s["chain_families_executable"]
    assert s["internal_errors"] == 0 and s["drift_hard_blocked"] >= 1 and s["kamino_refusals"] >= 2
    assert s["risk_reductions_executed"] >= 3 and s["illegitimate_edge_refusals"] >= 1
    assert sum(s["by_verdict"].values()) == s["decision_count"] == len(snap["decisions"])
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    for d in snap["decisions"]:
        assert d["paper_shadow_only"] is True and d["live_order_capable"] is False and d["directional_capital_units"] == "0"


EXPECTED = {
    "fl01-arbitrum-curve-usde-balancer": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl01-solana-cpmm-sol-kamino": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl01-sui-deepbook-cetus": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl01-hyperevm-v3-hype-morpho": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl01-base-balanced-aave-revert": ("REVERT_NO_TRADE", "ATOMIC_REVERT_GATE_FAILED"),
    "fl01-solana-drift-blocked": ("REFUSED", "DRIFT_PROTOCOL_HARD_BLOCKED"),
    "fl01-solana-kamino-zero-bp": ("REFUSED", "KAMINO_ZERO_BP_UNVERIFIED"),
    "fl01-solana-kamino-disabled": ("REFUSED", "KAMINO_RESERVE_FLASH_DISABLED"),
    "fl01-ethereum-sandwich-refused": ("REFUSED", "RETAIL_SANDWICH_FORBIDDEN"),
    "fl02-arbitrum-aave-weth": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-base-morpho-preliq": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-ethereum-euler-evc": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-solana-kamino-lend-marginfi": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-sui-bucket-deepbook": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-hyperevm-hyperlend-hype": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-hyperevm-felix-no-flash": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl02-arbitrum-aave-healthy": ("NO_ACTION", "POSITION_HEALTHY"),
    "fl03-ethereum-rotate-susde-to-pt": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl03-hyperevm-khype-depeg-deleverage": ("EXECUTE_SHADOW", "RISK_REDUCTION_IMMUNITY"),
    "fl03-sui-deleverage-r2-stress": ("EXECUTE_SHADOW", "RISK_REDUCTION_IMMUNITY"),
    "fl03-ethereum-rotate-no-trigger": ("NO_ACTION", "NO_ROTATION_TRIGGER"),
    "fl04-ethereum-enter-susde-5x": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl04-hyperevm-enter-blocked-r2": ("REFUSED", "R2_BOX_STRESS_ENTRY_BLOCKED"),
    "fl04-hyperevm-emergency-unwind": ("EXECUTE_SHADOW", "RISK_REDUCTION_IMMUNITY"),
    "fl04-solana-enter-jitosol-3x": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl04-sui-enter-not-delta-neutral": ("REFUSED", "NOT_DELTA_NEUTRAL_PAIR"),
    "fl05-usde-discount-atomic-exit": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl05-hype-discount-corewriter-hedge": ("EXECUTE_SHADOW", "ATOMIC_REVERT_GATE_PASSED"),
    "fl05-hype-gas-above-small-block": ("REFUSED", "HYPEREVM_SMALL_BLOCK_GAS_CAP"),
    "fl05-stale-core-mark": ("REFUSED", "STALE_CORE_MARK_TS_MS"),
}


def test_every_fixture_lands_on_its_expected_verdict(snap):
    got = by_id(snap)
    assert set(got) == set(EXPECTED)
    for sid, (verdict, reason) in EXPECTED.items():
        assert got[sid]["verdict"] == verdict, (sid, got[sid]["reasons"])
        assert reason in got[sid]["reasons"], (sid, got[sid]["reasons"])
    for d in snap["decisions"]:
        if d["verdict"] == "EXECUTE_SHADOW" and not d["is_risk_reduction"]:
            gate = d["economics"]["revert_gate"]
            assert gate["passed"] is True and int(gate["gross_profit_units"]) > int(gate["required_units"])
            assert int(d["economics"]["net_profit_units"]) > int(gate["safety_margin_units"]) >= 0


def test_flash_loan_boundary_note_is_honest(snap):
    note = snap["flash_loan_boundary_note"]
    for phrase in ("one atomic transaction", "liquidations", "collateral rotation", "cannot finance", "Overnight directional",
                   "carry", "CoreWriter", "never repay a flash loan"):
        assert phrase in note
    assert "Jito bundle" in snap["revert_cost_note"] and "burns gas" in snap["revert_cost_note"]
    assert "repaid only from HyperEVM legs" in snap["corewriter_settlement_note"]
    assert "u64" in snap["kernel_limits_note"]


# ------------------------------------------------------------------------------------------------ Rust kernels and parity
def test_rust_kernel_status_reports_all_13_kernels():
    st = E.rust_kernel_status()
    assert st["kernel_count"] == 13 == len(st["kernels"])
    assert set(st["kernels"].values()) <= {"rust", "python"}
    assert st["rust_kernel_count"] == sum(v == "rust" for v in st["kernels"].values())
    if CB.available():
        assert st["rust_built"] is True
    assert st["active_backend"] in ("rust", "python", "mixed")


def test_runtime_block_records_backend_and_latency(snap):
    assert snap["telemetry"]["rust_kernels"] == f"{snap['rust_core']['rust_kernel_count']}/13"
    for d in snap["decisions"]:
        rt = d["runtime"]
        assert re.fullmatch(r"\d+\.\d{3}", rt["kernel_latency_us"])
        assert rt["active_backend"] in ("rust", "python", "mixed", "none")
        if d["verdict"] == "EXECUTE_SHADOW":
            assert "speed_stack.jito_ev" in rt["kernels"] or d["is_risk_reduction"]
    cycle = by_id(snap)["fl01-solana-cpmm-sol-kamino"]["runtime"]["kernels"]
    assert {"solana_amm.cycle_borrow", "solana_amm.cycle_prescreen", "solana_amm.cpmm_quote", "speed_stack.jito_ev"} <= set(cycle)
    assert "multichain_amm.cycle_borrow" in by_id(snap)["fl01-arbitrum-curve-usde-balancer"]["runtime"]["kernels"]
    assert "multichain_amm.sui_deepbook_clob" in by_id(snap)["fl01-sui-deepbook-cetus"]["runtime"]["kernels"]


def test_rust_and_python_paths_give_identical_decisions(snap, monkeypatch):
    monkeypatch.setenv(CB.SWITCH, "0")
    py = E.build_snapshot(now_ms=NOW)
    assert py["rust_core"]["rust_kernel_count"] == 0 and py["rust_core"]["active_backend"] == "python"
    assert py["deterministic_content_sha256"] == snap["deterministic_content_sha256"]
    assert E.verify_snapshot(py)
    if CB.available():
        assert snap["rust_core"]["rust_kernel_count"] == 13 and snap["telemetry"]["active_backend"] == "rust"
        assert by_id(snap)["fl01-arbitrum-curve-usde-balancer"]["runtime"]["active_backend"] == "rust"
        assert py["snapshot_sha256"] != snap["snapshot_sha256"]          # the runtime blocks differ, the decisions do not


# ------------------------------------------------------------------------------------------------ FL01 and the revert gate
def test_fl01_reprices_every_leg_and_matches_the_kernel(snap):
    d = by_id(snap)["fl01-arbitrum-curve-usde-balancer"]
    legs = d["detail"]["legs"]
    assert legs[0]["amount_in_units"] == d["economics"]["principal_units"]
    assert legs[-1]["amount_out_units"] == d["economics"]["amount_out_units"]
    assert legs[0]["amount_out_units"] == legs[1]["amount_in_units"]
    req = fx("fl01-arbitrum-curve-usde-balancer")
    hops = [{k: v for k, v in h.items() if k != "venue"} for h in req["hops"]]
    k = CB.fast_optimal_multichain_cycle_borrow(hops, 0, 10_000, req["borrow_max"])
    assert str(k["borrow"]) == d["economics"]["principal_units"] and k["profitable"]
    sol = by_id(snap)["fl01-solana-cpmm-sol-kamino"]
    assert sol["detail"]["prescreen"]["passed"] is True
    assert sol["detail"]["flash_terms"]["fee_den"] == str(E.KAMINO_SF_SCALE)
    assert int(sol["economics"]["flash_fee_units"]) > 0


def test_revert_gate_is_strict_at_the_boundary():
    base = run(fx("fl01-arbitrum-curve-usde-balancer"))
    gate = base["economics"]["revert_gate"]
    margin = int(gate["gross_profit_units"]) - int(gate["flash_fee_units"]) - int(gate["gas_cost_units"]) - int(gate["priority_tip_units"])
    at = fx("fl01-arbitrum-curve-usde-balancer")
    at["safety_margin_units"] = margin                                   # gross == required: must revert
    d = run(at)
    assert d["verdict"] == "REVERT_NO_TRADE" and "ATOMIC_REVERT_GATE_FAILED" in d["reasons"]
    assert d["economics"]["loss_if_gate_fails_units"] == "0"
    at["safety_margin_units"] = margin - 1
    assert run(at)["verdict"] == "EXECUTE_SHADOW"


@pytest.mark.parametrize("gross,fee,gas,tip,safety", [
    (0, 0, 0, 0, 0), (1, 0, 0, 0, 0), (100, 10, 20, 30, 40), (100, 10, 20, 30, 39), (-5, 0, 1, 1, 0),
    (10 ** 30, 10 ** 20, 10 ** 10, 1, 7), (2, 1, 0, 0, 1),
])
def test_revert_gate_exact_and_kernel_agree(gross, fee, gas, tip, safety):
    g = E._revert_gate(E._Run(), gross, fee, gas, tip, safety)
    assert g["passed"] is (gross > fee + gas + tip + safety)
    assert int(g["net_profit_units"]) == gross - fee - gas - tip
    assert int(g["required_units"]) == fee + gas + tip + safety


def test_revert_gate_overflow_fails_closed():
    with pytest.raises(E._Refuse):
        E._revert_gate(E._Run(), 1 << 127, 0, 0, 0, 0)


def test_fl01_unprofitable_cycle_reverts_with_zero_loss(snap):
    d = by_id(snap)["fl01-base-balanced-aave-revert"]
    assert d["verdict"] == "REVERT_NO_TRADE" and d["economics"]["loss_if_gate_fails_units"] == "0"
    flat = fx("fl01-solana-cpmm-sol-kamino")
    flat["hops"][1] = E._cpmm(20_000 * E9, 3_000_000 * E6, "Same price pool")
    d = run(flat)
    assert d["verdict"] == "REVERT_NO_TRADE" and "PRESCREEN_NO_POSITIVE_CYCLE" in d["reasons"]


def test_fl01_structural_refusals():
    r = fx("fl01-arbitrum-curve-usde-balancer")
    assert "INVALID_HOPS" in run({**r, "hops": r["hops"][:1]})["reasons"]
    assert "HOP_KIND_NOT_ON_CHAIN" in run({**r, "hops": [E._cpmm(10, 10, "x"), E._cpmm(10, 10, "y")]})["reasons"]
    assert "LENDER_NOT_ON_CHAIN" in run({**r, "lender": "KAMINO", "kamino_flash_loan_fee_sf": 1})["reasons"]
    assert "UNKNOWN_FLASH_LENDER" in run({**r, "lender": "SOME_LENDER"})["reasons"]
    assert "OUT_OF_RANGE_BORROW_MIN" in run({**r, "borrow_min": r["borrow_max"] + 1})["reasons"]
    assert "UNKNOWN_CHAIN" in run({**r, "chain": "POLYGON"})["reasons"]
    eth = {**fx("fl01-arbitrum-curve-usde-balancer"), "chain": "ETHEREUM", "gas_used": 16_777_217}
    assert "TX_EXCEEDS_PROTOCOL_GAS_LIMIT" in run(eth)["reasons"]
    sol = {**fx("fl01-solana-cpmm-sol-kamino"), "gas_used": 1_400_001}
    assert "TX_EXCEEDS_PROTOCOL_GAS_LIMIT" in run(sol)["reasons"]


def test_entry_throttle_and_freshness_refuse_entries():
    r = fx("fl01-hyperevm-v3-hype-morpho")
    assert run({**r, "entry_throttle_remaining": 0})["reasons"] == ["ENTRY_THROTTLE_EXHAUSTED"]
    assert run({**r, "quote_ts_ms": NOW - 60_000})["reasons"] == ["STALE_QUOTE_TS_MS"]
    assert run({**r, "quote_ts_ms": NOW + 1})["reasons"] == ["FUTURE_QUOTE_TS_MS"]
    assert run({**r, "quote_ts_ms": NOW - 2_000})["verdict"] == "EXECUTE_SHADOW"             # exactly the chain's max age
    assert "OUT_OF_RANGE_MAX_QUOTE_AGE_MS" in run({**r, "max_quote_age_ms": 999_999})["reasons"]
    assert run({**r, "max_quote_age_ms": 100})["reasons"] == ["STALE_QUOTE_TS_MS"]


# ------------------------------------------------------------------------------------------------ Drift, Kamino and lender fees
@pytest.mark.parametrize("mutate", [
    lambda r: r.update(lender="DRIFT"),
    lambda r: r.update(lender="drift-v2"),
    lambda r: r.update(venue="Drift Protocol"),
    lambda r: r["hops"][0].update(venue="Drift AMM"),
])
def test_drift_is_hard_blocked_everywhere(mutate):
    r = fx("fl01-solana-cpmm-sol-kamino")
    mutate(r)
    d = run(r)
    assert d["verdict"] == "REFUSED" and d["reasons"] == ["DRIFT_PROTOCOL_HARD_BLOCKED"]


def test_drift_blocked_as_liquidation_protocol_and_fl05_venue():
    liq = fx("fl02-solana-kamino-lend-marginfi")
    liq["protocol"] = "DRIFT"
    assert run(liq)["reasons"] == ["DRIFT_PROTOCOL_HARD_BLOCKED"]
    f5 = fx("fl05-usde-discount-atomic-exit")
    f5["exit_hop"]["venue"] = "drift spot"
    assert run(f5)["reasons"] == ["DRIFT_PROTOCOL_HARD_BLOCKED"]


@pytest.mark.parametrize("sf,referral,code", [
    (0, 0, "KAMINO_ZERO_BP_UNVERIFIED"),
    ((1 << 64) - 1, 0, "KAMINO_RESERVE_FLASH_DISABLED"),
    (2 * (1 << 60) // 10_000, 0, "KAMINO_FEE_ABOVE_1BP_CEILING"),
    ((1 << 60) // 10_000, 1, "KAMINO_FEE_ABOVE_1BP_CEILING"),            # the referral share counts against the ceiling
    ((1 << 60) + 1, 0, "KAMINO_FEE_ABOVE_100_PCT"),
    (True, 0, "INVALID_KAMINO_FLASH_LOAN_FEE_SF"),
    (1.0, 0, "INVALID_KAMINO_FLASH_LOAN_FEE_SF"),
    ("115292150460684", 0, "INVALID_KAMINO_FLASH_LOAN_FEE_SF"),
])
def test_kamino_reserve_fee_guards(sf, referral, code):
    r = fx("fl01-solana-cpmm-sol-kamino")
    r["kamino_flash_loan_fee_sf"], r["kamino_referral_bps"] = sf, referral
    d = run(r)
    assert d["verdict"] == "REFUSED" and d["reasons"] == [code]


def test_kamino_missing_fee_is_refused_and_one_bp_is_accepted():
    r = fx("fl01-solana-cpmm-sol-kamino")
    del r["kamino_flash_loan_fee_sf"]
    assert run(r)["reasons"] == ["MISSING_KAMINO_FLASH_LOAN_FEE_SF"]
    ok = fx("fl01-solana-cpmm-sol-kamino")
    d = run(ok)
    assert d["verdict"] == "EXECUTE_SHADOW"
    borrow, fee = int(d["economics"]["principal_units"]), int(d["economics"]["flash_fee_units"])
    assert fee == -((-borrow * ((1 << 60) // 10_000)) // (1 << 60))


def test_unverified_zero_fee_and_fee_drift_are_refused():
    r = fx("fl02-arbitrum-aave-weth")
    assert run({**r, "observed_flash_fee_bps": "0"})["reasons"] == ["ZERO_FEE_UNVERIFIED"]
    assert run({**r, "observed_flash_fee_bps": "9"})["reasons"] == ["FLASH_FEE_UNVERIFIED_MISMATCH"]
    assert run({**r, "observed_flash_fee_bps": "5"})["verdict"] == "EXECUTE_SHADOW"
    assert run({**r, "observed_flash_fee_bps": float("nan")})["reasons"] == ["INVALID_OBSERVED_FLASH_FEE_BPS"]


# ------------------------------------------------------------------------------------------------ legal edges only
@pytest.mark.parametrize("source,code", [
    ("SANDWICH", "RETAIL_SANDWICH_FORBIDDEN"), ("front_run", "FRONT_RUN_FORBIDDEN"),
    ("JIT_AROUND_USER_ORDER", "FRONT_RUN_FORBIDDEN"), ("CUSTOMER_ORDER_FLOW", "CUSTOMER_FLOW_FORBIDDEN"),
    ("SOMETHING_ELSE", "OPPORTUNITY_SOURCE_NOT_ALLOWED"), (7, "INVALID_OPPORTUNITY_SOURCE"),
])
def test_only_legal_clean_edges(source, code):
    r = fx("fl01-hyperevm-v3-hype-morpho")
    r["opportunity_source"] = source
    assert run(r)["reasons"] == [code]


def test_pending_customer_tx_dependence_is_refused_even_for_risk_reductions():
    assert run({**fx("fl01-hyperevm-v3-hype-morpho"), "depends_on_pending_user_tx": True})["reasons"] == ["FRONT_RUN_FORBIDDEN"]
    assert run({**fx("fl04-hyperevm-emergency-unwind"), "opportunity_source": "SANDWICH"})["reasons"] == ["RETAIL_SANDWICH_FORBIDDEN"]
    assert run({**fx("fl03-ethereum-rotate-susde-to-pt"), "opportunity_source": "STATE_DISLOCATION"})["reasons"] == [
        "OPPORTUNITY_SOURCE_NOT_ALLOWED"]
    assert "INVALID_DEPENDS_ON_PENDING_USER_TX" in run({**fx("fl01-hyperevm-v3-hype-morpho"),
                                                        "depends_on_pending_user_tx": "no"})["reasons"]


# ------------------------------------------------------------------------------------------------ fail closed on bad numbers
BAD_NUMBERS = [True, False, float("nan"), float("inf"), -float("inf"), 1.5, "NaN", "Infinity", "-Infinity", "1e999",
               Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), None, [], "abc"]


@pytest.mark.parametrize("bad", BAD_NUMBERS)
@pytest.mark.parametrize("field", ["borrow_max", "gas_cost_units", "priority_tip_units", "safety_margin_units", "gas_used",
                                   "quote_ts_ms"])
def test_fl01_fails_closed_on_bad_integers(field, bad):
    r = fx("fl01-arbitrum-curve-usde-balancer")
    r[field] = bad
    d = run(r)
    assert d["verdict"] == "REFUSED" and d["economics"] is None


@pytest.mark.parametrize("bad", BAD_NUMBERS + [0, "-3000", "0"])
def test_fl02_fails_closed_on_bad_prices(bad):
    r = fx("fl02-arbitrum-aave-weth")
    r["position"]["collateral_price"] = bad
    d = run(r)
    assert d["verdict"] == "REFUSED" and any(c.endswith("COLLATERAL_PRICE") for c in d["reasons"])


@pytest.mark.parametrize("field,bad", [("collateral_units", -1), ("collateral_units", 0), ("debt_units", True),
                                       ("debt_units", 1.0), ("liquidation_bonus_bps", 0), ("liquidation_threshold_bps", 10_001)])
def test_fl02_fails_closed_on_bad_position_fields(field, bad):
    r = fx("fl02-arbitrum-aave-weth")
    r["position"][field] = bad
    assert run(r)["verdict"] == "REFUSED"


@pytest.mark.parametrize("now_ms", [None, True, 1.5, -1, 1 << 64, "1764480000000"])
def test_bad_clock_and_bad_requests_fail_closed(now_ms):
    assert E.evaluate(fx("fl01-arbitrum-curve-usde-balancer"), now_ms=now_ms)["reasons"] == ["INVALID_NOW_MS"]
    with pytest.raises(ValueError):
        E.build_snapshot(now_ms=now_ms)


def test_malformed_requests_never_raise():
    for req in (None, "x", 1, [], {}, {"pattern": "NOPE"}, {"pattern": E.PATTERN_FL01}, {"pattern": E.PATTERN_FL05, "chain": "SUI"}):
        d = E.evaluate(req, now_ms=NOW)
        assert d["verdict"] == "REFUSED" and d["reasons"]


def test_mutation_battery_never_raises_or_errors():
    bad = [None, True, float("nan"), -1, 0, 1 << 200, "NaN", "", Decimal("sNaN"), {}, (1,), "DRIFT"]
    for r in E.default_scenarios(NOW):
        for k in list(r):
            for b in bad:
                m = copy.deepcopy(r)
                m[k] = b
                run(m)
        for nested in ("position", "depeg"):
            for k in list(r.get(nested, {})):
                for b in bad:
                    m = copy.deepcopy(r)
                    m[nested][k] = b
                    run(m)


# ------------------------------------------------------------------------------------------------ FL02 liquidations
def test_fl02_health_factor_boundary_is_strict():
    r = fx("fl02-arbitrum-aave-weth")
    r["position"]["debt_units"] = 247_500 * E6                          # 300k * 0.825 / 247.5k == 1 exactly: healthy
    d = run(r)
    assert d["verdict"] == "NO_ACTION" and d["detail"]["health_factor"] == "1.000000000000"
    r["position"]["debt_units"] += 1
    d = run(r)
    assert d["detail"]["mode"] == "LIQUIDATION" and d["verdict"] == "EXECUTE_SHADOW"


def test_fl02_aave_close_factor_switches_below_hf_095():
    d = run(fx("fl02-arbitrum-aave-weth"))
    assert d["detail"]["close_factor"] == "0.500000" and d["detail"]["max_repay_units"] == str(125_000 * E6)
    deep = fx("fl02-arbitrum-aave-weth")
    deep["position"]["debt_units"] = 270_000 * E6                       # HF 0.9167 < 0.95: 100 % close factor
    d = run(deep)
    assert d["detail"]["close_factor"] == "1.000000"
    seized = int(d["detail"]["seized_collateral_units"])
    repay = int(d["detail"]["repay_units"])
    assert seized == repay * 105 * E18 // (100 * 3000 * E6) and seized <= 100 * E18


def test_fl02_morpho_lif_and_preliquidation_ramp():
    r = fx("fl02-base-morpho-preliq")
    d = run(r)
    assert d["detail"]["mode"] == "PRELIQUIDATION" and d["detail"]["requires_borrower_opt_in"] is True
    assert d["detail"]["close_factor"] == "0.425000" and d["detail"]["seize_multiplier"] == "1.03500000"
    hard = fx("fl02-base-morpho-preliq")
    hard["position"]["debt_units"] = 262_000 * E6
    del hard["position"]["preliq"]
    d = run(hard)
    lif = min(Fraction(115, 100), 1 / (Fraction(3, 10) * Fraction(8_600, 10_000) + Fraction(7, 10)))
    assert d["detail"]["mode"] == "LIQUIDATION" and d["detail"]["seize_multiplier"] == E._dfr(lif, 8)
    bad = fx("fl02-base-morpho-preliq")
    bad["position"]["preliq"]["pre_lif_2_bps"] = 11_700                  # above 1 / LLTV
    assert run(bad)["reasons"] == ["INVALID_PRELIQ_PARAMS"]
    healthy = fx("fl02-base-morpho-preliq")
    healthy["position"]["debt_units"] = 230_000 * E6                     # LTV 0.767 < preLLTV
    assert run(healthy)["verdict"] == "NO_ACTION"


def test_fl02_repay_search_beats_every_grid_point():
    r = fx("fl02-solana-kamino-lend-marginfi")
    d = run(r)
    best = int(d["economics"]["gross_profit_units"])
    hop = E._clean_hop(r["swap_hop"], "SOLANA")
    mult, p_units = Fraction(10_500, 10_000), Fraction(150 * E6, E9)
    cap = int(d["detail"]["max_repay_units"])
    for k in range(1, 41):
        x = cap * k // 40
        out = E._try_quote(E._Run(), hop, (Fraction(x) * mult / p_units).__floor__())
        assert out is None or out - x <= best
    assert int(d["detail"]["search_evaluations"]) <= 2 * E._SEARCH_MAX_ROUNDS + 10


def test_fl02_felix_needs_no_flash_loan(snap):
    d = by_id(snap)["fl02-hyperevm-felix-no-flash"]
    assert d["lender"] == "NONE_FLASH_NOT_REQUIRED" and d["economics"]["principal_units"] == "0"
    assert d["economics"]["flash_fee_units"] == "0" and d["detail"]["reward_collateral_units"] == str(2 * E18)
    assert d["detail"]["stability_pool_absorbs_debt"] is True


def test_fl02_unprofitable_liquidation_reverts():
    r = fx("fl02-arbitrum-aave-weth")
    r["swap_hop"] = E._v3("2800", 18, 6, 10 ** 15, True, 3_000, "Thin pool")    # thin and below the oracle
    d = run(r)
    assert d["verdict"] == "REVERT_NO_TRADE"
    assert d["economics"] is None or d["economics"]["loss_if_gate_fails_units"] == "0"


def test_fl02_protocol_and_chain_checks():
    r = fx("fl02-arbitrum-aave-weth")
    assert run({**r, "protocol": "FELIX_CDP"})["reasons"] == ["PROTOCOL_NOT_ON_CHAIN"]
    assert run({**r, "protocol": "COMPOUND"})["reasons"] == ["UNKNOWN_LIQUIDATION_PROTOCOL"]
    assert run({**r, "oracle_ts_ms": NOW - 10 ** 6})["reasons"] == ["STALE_ORACLE_TS_MS"]


# ------------------------------------------------------------------------------------------------ FL03 rotation and deleverage
def test_fl03_risk_reduction_is_never_blocked_by_throttles_stress_or_freshness(snap):
    d = by_id(snap)["fl03-hyperevm-khype-depeg-deleverage"]
    assert d["is_risk_reduction"] is True and d["verdict"] == "EXECUTE_SHADOW"
    assert {"DEPEG_5_SIGMA", "R2_BOX_CRISIS"} <= set(d["detail"]["triggers"])
    assert {"ENTRY_THROTTLE_EXHAUSTED_IGNORED_FOR_RISK_REDUCTION", "STALE_QUOTE_TS_MS_IGNORED_FOR_RISK_REDUCTION",
            "HYPEREVM_SMALL_BLOCK_GAS_CAP_EXCEEDED_ROUTES_TO_BIG_BLOCK"} <= set(d["warnings"])
    r = fx("fl03-hyperevm-khype-depeg-deleverage")
    r.update(quote_ts_ms=NOW + 10 ** 6, box_stress_bp="NaN", gas_cost_units=float("nan"), yield_from_apy_bps="Infinity",
             entry_throttle_remaining=True, gas_used=-1)
    d = run(r)
    assert d["verdict"] == "EXECUTE_SHADOW" and "RISK_REDUCTION_IMMUNITY" in d["reasons"]
    assert any(w.startswith("FUTURE_QUOTE_TS_MS") for w in d["warnings"])
    assert any(w.startswith("INVALID_BOX_STRESS_BP") for w in d["warnings"])


def test_fl03_deleverage_math_is_solvent_and_exact(snap):
    d = by_id(snap)["fl03-hyperevm-khype-depeg-deleverage"]
    det, eco = d["detail"], d["economics"]
    proceeds, repay, fee = int(det["proceeds_units"]), int(det["repay_units"]), int(eco["flash_fee_units"])
    assert repay + fee <= proceeds and repay + 1 + -((-(repay + 1) * 4) // 10_000) > proceeds
    assert int(det["debt_after_units"]) == 8_500 * E18 - repay
    assert Decimal(det["health_factor_after"]) > Decimal(det["health_factor_before"]) >= 1
    assert Decimal(det["residual_equity_after_units"]) >= 0 and eco["solvency_gate"]["passed"] is True


def test_fl03_partial_fallback_halves_until_solvent():
    r = {"pattern": E.PATTERN_FL03, "scenario_id": "partial", "chain": "SOLANA", "lender": "MARGINFI_V2", "mode": "DELEVERAGE",
         "quote_ts_ms": NOW, "gas_used": 400_000, "gas_cost_units": 0, "priority_tip_units": 0, "safety_margin_units": 0,
         "position": {"collateral_asset": "SOL", "collateral_units": 1_000, "collateral_price": "1", "collateral_decimals": 6,
                      "debt_units": 700, "debt_decimals": 6, "liquidation_threshold_bps": 9_000},
         "swap_hop": E._cpmm(2_000, 2_000, "Thin pool", 0, 10_000)}           # selling all 1,000 cannot repay 700
    d = run(r)
    assert d["verdict"] == "EXECUTE_SHADOW" and "PARTIAL_DELEVERAGE_SOLVENT" in d["reasons"]
    assert d["detail"]["partial_halvings"] >= 1 and int(d["detail"]["executed_sell_units"]) < 1_000
    assert d["detail"]["health_factor_improves"] is True and "DELEVERAGE_LOWERS_HEALTH_FACTOR" not in d["warnings"]
    lossy = copy.deepcopy(r)                                             # solvent but value-destroying: executes, flagged
    lossy["swap_hop"] = E._cpmm(1_000, 10, "Broken pool", 0, 10_000)
    d = run(lossy)
    assert d["verdict"] == "EXECUTE_SHADOW" and "DELEVERAGE_LOWERS_HEALTH_FACTOR" in d["warnings"]
    hopeless = copy.deepcopy(lossy)                                      # no size leaves HF >= 1: escalate
    hopeless["position"]["debt_units"] = 880
    d = run(hopeless)
    assert d["verdict"] == "REVERT_NO_TRADE"
    assert {"ATOMIC_SOLVENCY_FAILED", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"} <= set(d["reasons"])


def test_fl03_rotation_entry_gates_apply_without_a_risk_trigger():
    r = fx("fl03-ethereum-rotate-susde-to-pt")
    assert run({**r, "entry_throttle_remaining": 0})["reasons"] == ["ENTRY_THROTTLE_EXHAUSTED"]
    assert run({**r, "quote_ts_ms": NOW - 10 ** 6})["reasons"] == ["STALE_QUOTE_TS_MS"]
    assert run({**r, "yield_to_apy_bps": "NaN"})["reasons"] == ["INVALID_YIELD_TO_APY_BPS"]
    forced = {**r, "entry_throttle_remaining": 0, "depeg": {"peg_price": "1", "observed_price": "0.95", "sigma": "0.005"}}
    d = run(forced)
    assert d["verdict"] == "EXECUTE_SHADOW" and d["is_risk_reduction"] and "ROTATION_SOLVENT" in d["reasons"]
    explicit = {**r, "is_risk_reduction": True, "quote_ts_ms": NOW + 5}
    assert run(explicit)["verdict"] == "EXECUTE_SHADOW"
    assert run({**r, "position": {**r["position"], "target_asset": "SOL"}})["reasons"] == ["INVALID_TARGET_ASSET"]


def test_fl03_rotation_economics(snap):
    d = by_id(snap)["fl03-ethereum-rotate-susde-to-pt"]
    assert "YIELD_SPREAD_FLIP" in d["detail"]["triggers"] and d["is_risk_reduction"] is False
    gross = int(d["economics"]["gross_profit_units"])
    assert gross == int(d["detail"]["yield_benefit_units"]) - math.ceil(Decimal(d["detail"]["swap_value_loss_units"]))
    assert Decimal(d["detail"]["health_factor_after"]) >= Decimal("1.10")


# ------------------------------------------------------------------------------------------------ FL04 loops
def test_fl04_entry_carry_formula_and_gas_savings(snap):
    d = by_id(snap)["fl04-ethereum-enter-susde-5x"]
    det = d["detail"]
    ltv = Decimal(det["ltv"])
    carry = Decimal("1200") - Decimal("700") * ltv - Decimal(det["amortised_cost_bps"])
    assert abs(carry - Decimal(det["net_carry_bps"])) < Decimal("0.001")
    assert det["hurdle_passed"] is True and Decimal(det["effective_leverage"]) > 4
    assert det["iterative_rounds_replaced"] == 6 and Decimal(det["gas_savings_x"]) >= Decimal("4.5")
    assert int(det["flash_principal_units"]) == 400_000 * E6 and det["own_equity_units"] == str(100_000 * E6)
    assert Decimal(det["health_factor_after"]) >= Decimal("1.10")


@pytest.mark.parametrize("change,code", [
    ({"box_stress_bp": "100"}, "R2_BOX_STRESS_ENTRY_BLOCKED"),
    ({"box_stress_bp": "131"}, "R2_BOX_CRISIS_ENTRY_BLOCKED"),
    ({"utilization_bps": "9500"}, "JUMP_RATE_BORROW_SPIKE_ENTRY_BLOCKED"),
    ({"depeg": {"peg_price": "1", "observed_price": "0.97", "sigma": "0.005"}}, "DEPEG_5_SIGMA_ENTRY_BLOCKED"),
    ({"entry_throttle_remaining": 0}, "ENTRY_THROTTLE_EXHAUSTED"),
    ({"quote_ts_ms": NOW + 1}, "FUTURE_QUOTE_TS_MS"),
    ({"leverage": "6"}, "OUT_OF_RANGE_LEVERAGE"),
    ({"leverage": "1.5"}, "OUT_OF_RANGE_LEVERAGE"),
    ({"leverage": 5.0}, "INVALID_LEVERAGE"),
    ({"box_stress_bp": "NaN"}, "INVALID_BOX_STRESS_BP"),
])
def test_fl04_entry_gates(change, code):
    r = fx("fl04-ethereum-enter-susde-5x")
    r.update(change)
    d = run(r)
    assert d["verdict"] == "REFUSED" and code in d["reasons"], d["reasons"]


def test_fl04_entry_requires_r2_telemetry_and_delta_neutral_pair():
    r = fx("fl04-ethereum-enter-susde-5x")
    del r["box_stress_bp"]
    assert run(r)["reasons"] == ["MISSING_BOX_STRESS_BP"]
    r = fx("fl04-ethereum-enter-susde-5x")
    r["collateral_asset"] = "wstETH"
    assert run(r)["reasons"] == ["NOT_DELTA_NEUTRAL_PAIR"]


def test_fl04_entry_reverts_on_ltv_or_negative_carry():
    over = fx("fl04-ethereum-enter-susde-5x")
    over["max_ltv_bps"] = 7_000
    assert "ATOMIC_BORROW_ABOVE_MAX_LTV_WOULD_REVERT" in run(over)["reasons"]
    thin = fx("fl04-ethereum-enter-susde-5x")
    thin["min_hurdle_bps"] = "700"                                       # carry ~614 bp clears the gate, not this hurdle
    d = run(thin)
    assert d["verdict"] == "REVERT_NO_TRADE" and "NET_CARRY_BELOW_HURDLE" in d["reasons"]
    assert d["economics"]["revert_gate"]["passed"] is True and d["detail"]["hurdle_passed"] is False
    upside_down = fx("fl04-ethereum-enter-susde-5x")
    upside_down["borrow_apy_bps"] = "1450"
    assert run(upside_down)["reasons"] == ["BORROW_ABOVE_YIELD_ENTRY_BLOCKED"]


def test_fl04_emergency_unwind_is_never_blocked(snap):
    d = by_id(snap)["fl04-hyperevm-emergency-unwind"]
    assert d["verdict"] == "EXECUTE_SHADOW" and d["is_risk_reduction"] and "FULL_UNWIND_SOLVENT" in d["reasons"]
    assert {"BORROW_ABOVE_YIELD", "R2_BOX_CRISIS"} <= set(d["detail"]["triggers"])
    assert d["detail"]["debt_after_units"] == "0" and d["detail"]["health_factor_after"] == "NO_DEBT"
    assert int(d["detail"]["surplus_to_owner_units"]) > 0
    r = fx("fl04-hyperevm-emergency-unwind")
    r.update(yield_apy_bps="NaN", borrow_apy_bps=float("inf"), emergency_unwind="yes", priority_tip_units=-1,
             quote_ts_ms="stale", gas_used=10 ** 9)
    d = run(r)
    assert d["verdict"] == "EXECUTE_SHADOW" and d["detail"]["emergency_unwind"] is True
    voluntary = fx("fl04-hyperevm-emergency-unwind")
    voluntary.update(emergency_unwind=False, box_stress_bp="10", borrow_apy_bps="100", quote_ts_ms=NOW)
    assert run(voluntary)["verdict"] == "EXECUTE_SHADOW"


def test_fl04_unwind_on_a_protocol_gas_limit_escalates():
    r = {**fx("fl04-solana-enter-jitosol-3x"), "mode": "UNWIND", "collateral_units": 2_000 * E9, "debt_units": 2_000 * E9,
         "gas_used": 1_400_001}
    d = run(r)
    assert d["verdict"] == "REFUSED"
    assert {"TX_EXCEEDS_PROTOCOL_GAS_LIMIT", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"} <= set(d["reasons"])


def test_iterative_round_counter():
    assert E._iterative_rounds(Fraction(5), Fraction(9, 10)) == 6
    assert E._iterative_rounds(Fraction(2), Fraction(1, 2)) is None                      # 1 / (1 - 0.5) == 2 is never reached
    assert E._iterative_rounds(Fraction(3), Fraction(85, 100)) == 3


# ------------------------------------------------------------------------------------------------ FL05 HyperEVM CoreWriter
def test_fl05_atomic_exit_verified_by_core_mark(snap):
    d = by_id(snap)["fl05-usde-discount-atomic-exit"]
    assert d["detail"]["corewriter_leg"] is None and Decimal(d["detail"]["dislocation_bps"]) >= 10
    assert Decimal(d["detail"]["entry_exec_px"]) < Decimal(d["detail"]["core_mark_px"])
    assert int(d["detail"]["exit_out_units"]) >= int(d["economics"]["principal_units"]) + int(d["economics"]["flash_fee_units"])


def test_fl05_corewriter_never_repays_the_flash_loan(snap):
    d = by_id(snap)["fl05-hype-discount-corewriter-hedge"]
    leg = d["detail"]["corewriter_leg"]
    assert leg["async_settlement"] is True and leg["repays_flash"] is False
    borrow, fee = int(d["economics"]["principal_units"]), int(d["economics"]["flash_fee_units"])
    assert int(d["detail"]["exit_out_units"]) >= borrow + fee
    value = int(leg["residual_value_units"])
    assert value > 0 and int(leg["hedge_fee_units"]) == -((-value * 45) // 100_000)
    expect = math.ceil(value * 3 * Decimal("0.05") * (Decimal(5_000) / Decimal(86_400_000)).sqrt())
    assert int(leg["delay_buffer_units"]) >= 1 and abs(int(leg["delay_buffer_units"]) - expect) <= 1
    gross = int(d["economics"]["gross_profit_units"])
    assert gross == int(d["detail"]["exit_out_units"]) - borrow + value - int(leg["delay_buffer_units"]) - int(leg["hedge_fee_units"])


def test_fl05_gas_cap_boundary_and_guards():
    r = fx("fl05-hype-gas-above-small-block")
    r["gas_used"] = 2_700_000
    assert run(r)["verdict"] == "EXECUTE_SHADOW"
    r["gas_used"] = 2_700_001
    assert run(r)["reasons"] == ["HYPEREVM_SMALL_BLOCK_GAS_CAP"]
    base = fx("fl05-hype-discount-corewriter-hedge")
    assert run({**base, "corewriter_delay_ms": 10_001})["reasons"] == ["COREWRITER_DELAY_ABOVE_MAX"]
    assert run({**base, "direction": "PREMIUM"})["reasons"] == ["COREWRITER_MODE_DISCOUNT_ONLY"]
    assert run({**base, "chain": "BASE"})["reasons"] == ["FL05_HYPEREVM_ONLY"]
    assert run({**base, "lender": "AAVE_V3"})["reasons"] == ["LENDER_NOT_ON_CHAIN"]
    assert run({**base, "asset": "WETH"})["reasons"] == ["INVALID_ASSET"]
    assert run({**base, "core_mark_ts_ms": NOW + 1})["reasons"] == ["FUTURE_CORE_MARK_TS_MS"]
    assert run({**base, "core_sigma_1d": "NaN"})["reasons"] == ["INVALID_CORE_SIGMA_1D"]
    d = run({**base, "min_verified_dislocation_bps": "500"})
    assert d["verdict"] == "NO_ACTION" and d["reasons"] == ["DISLOCATION_NOT_VERIFIED_BY_CORE_MARK"]


def test_fl05_premium_direction_borrows_the_asset():
    usde_rich = E._v3("1.0150", 18, 6, math.isqrt(20_000_000 * E18 * 20_000_000 * E6), True, 100, "Pool USDe rich")
    usde_back = E._v3("0.9995", 18, 6, math.isqrt(20_000_000 * E18 * 20_000_000 * E6), False, 100, "Pool USDe fair")
    r = {**fx("fl05-usde-discount-atomic-exit"), "direction": "PREMIUM", "entry_hop": usde_rich, "exit_hop": usde_back,
         "borrow_max": 18 * E18, "gas_cost_units": 10 ** 12, "priority_tip_units": 10 ** 12, "safety_margin_units": 10 ** 12}
    d = run(r)
    assert d["verdict"] == "EXECUTE_SHADOW" and Decimal(d["detail"]["dislocation_bps"]) > 100
    assert Decimal(d["detail"]["entry_exec_px"]) > Decimal("0.9995")


# ------------------------------------------------------------------------------------------------ viewer safety and seals
def test_viewer_safety(snap):
    text = json.dumps(snap)
    assert "0x" not in text.lower()
    assert not re.search(r"[A-Za-z]:\\\\|/(Users|home|tmp)/|\\\\Users", text)
    assert not re.search(r"private.?key|secret|mnemonic|seed phrase|api.?key", text, re.I)
    assert run({**fx("fl01-hyperevm-v3-hype-morpho"), "scenario_id": "0xdeadbeef"})["reasons"] == ["INVALID_SCENARIO_ID"]
    assert run({**fx("fl01-hyperevm-v3-hype-morpho"), "scenario_id": "C:\\Users\\x"})["reasons"] == ["INVALID_SCENARIO_ID"]
    r = fx("fl01-hyperevm-v3-hype-morpho")
    r["hops"][0]["venue"] = "0x5555deadbeef"
    assert run(r)["reasons"] == ["INVALID_HOP_VENUE"]


def test_snapshot_seal_verifies_and_detects_tampering(snap):
    assert E.verify_snapshot(snap)
    assert re.fullmatch(r"[0-9a-f]{64}", snap["snapshot_sha256"])
    assert re.fullmatch(r"[0-9a-f]{64}", snap["deterministic_content_sha256"])
    for path, value in ((("decisions", 0, "economics", "net_profit_units"), "999"),
                        (("decisions", 0, "verdict"), "REFUSED"),
                        (("decisions", 0, "runtime", "kernel_latency_us"), "0.000"),
                        (("summary", "decision_count"), 1),
                        (("flash_loan_boundary_note",), "flash loans finance overnight carry"),
                        (("live_order_capable",), True)):
        t = copy.deepcopy(snap)
        node = t
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
        assert not E.verify_snapshot(t), path
    t = copy.deepcopy(snap)
    del t["snapshot_sha256"]
    assert not E.verify_snapshot(t)
    t = copy.deepcopy(snap)
    t["decisions"][0]["economics"]["net_profit_units"] = float("nan")
    assert not E.verify_snapshot(t)
    assert not E.verify_snapshot(None) and not E.verify_snapshot({"schema": "other"})


def test_snapshot_is_deterministic_for_the_same_clock(snap):
    again = E.build_snapshot(now_ms=NOW)
    assert again["deterministic_content_sha256"] == snap["deterministic_content_sha256"]
    assert E.build_snapshot(now_ms=NOW + 1)["deterministic_content_sha256"] != snap["deterministic_content_sha256"]
    custom = E.build_snapshot([fx("fl02-arbitrum-aave-weth")], now_ms=NOW)
    assert custom["summary"]["decision_count"] == 1 and E.verify_snapshot(custom)


def test_cli_prints_the_summary(capsys):
    assert E.main(["--now-ms", str(NOW)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == E.SCHEMA and out["summary"]["internal_errors"] == 0
