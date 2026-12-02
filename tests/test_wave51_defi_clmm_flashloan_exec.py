"""Wave 51-3 (Lane B): DeFi yield / CLMM LP live rail and flashloan/MEV coordinator.

Deterministic offline simulation only: tmp journals, tmp GLOBAL_HALT flags, injected env and clock, and the default no-op
transport (or a recording/raising fake). No key, no RPC, no relay, no network.
"""
from __future__ import annotations

import ast
import itertools
import json
import os
import random
import re
import sys
import threading
import time
import types
from decimal import Decimal
from pathlib import Path

import pytest

from apex.live import defi_yield_clmm_exec as dx
from apex.live import flashloan_mev_coordinator as fm
from apex.live.defi_yield_clmm_exec import (
    DefiYieldClmmRail,
    DisarmedNoopTransport,
    FieldError,
    to_decimal,
    to_int,
    verify_journal_file,
)
from apex.live.flashloan_mev_coordinator import FlashloanMevCoordinator

ROOT = Path(__file__).resolve().parents[1]
DEFI_ARMED = {dx.ARM_ENV: "1"}
MEV_ARMED = {fm.ARM_ENV: "1"}
EVM_ADDR = "0x" + "ab12" * 10
EVM_ADDR_2 = "0x" + "cd34" * 10
SOL_ADDR = "Meteora" + "1" * 30
REDUCTIONS = ("REPAY", "WITHDRAW", "DELEVERAGE", "HALT", "GLOBAL_HALT", "FLATTEN")
CLMM_CHANNEL = {**{c: "private_relay" for c in fm.EVM_CHAINS}, "solana": "jito_bundle", "sui": "atomic_ptb"}


def _clock():
    tick = itertools.count(1_764_633_600_000)
    return lambda: next(tick)


class RecordingTransport(DisarmedNoopTransport):
    name = "recording_fake"


class RaisingTransport:
    def __init__(self) -> None:
        self.calls = 0

    def submit(self, intent):
        self.calls += 1
        raise RuntimeError("relay https://example.invalid/secret-token-would-leak-here")


def _rail(tmp_path: Path, *, env=None, cap="10000", transport=None, **kw) -> DefiYieldClmmRail:
    return DefiYieldClmmRail(
        tmp_path / "defi_journal.json",
        transport=transport if transport is not None else RecordingTransport(),
        env=DEFI_ARMED if env is None else env,
        halt_path=tmp_path / "GLOBAL_HALT",
        max_action_notional_usd=cap,
        clock_ms=_clock(),
        notify=lambda _m: None,
        **kw,
    )


def _coord(tmp_path: Path, *, env=None, transport=None, name="mev_journal.json") -> FlashloanMevCoordinator:
    return FlashloanMevCoordinator(
        tmp_path / name,
        transport=transport if transport is not None else RecordingTransport(),
        env=MEV_ARMED if env is None else env,
        halt_path=tmp_path / "GLOBAL_HALT",
        clock_ms=_clock(),
        notify=lambda _m: None,
    )


def lending(**over):
    req = {"action": "SUPPLY", "protocol": "aave_v3", "contract": EVM_ADDR, "intent_key": "w51-aave-0001",
           "amount_usd": "1000", "max_slippage_bp": "30", "deadline_s": "120", "telemetry_age_s": "3", "post_hf": "1.80"}
    req.update(over)
    return req


def clmm(**over):
    req = {"action": "ADD_LIQUIDITY", "protocol": "hyperswap_v3", "contract": EVM_ADDR, "intent_key": "w51-lp-0001",
           "amount_usd": "2500", "max_slippage_bp": "25", "deadline_s": "90", "telemetry_age_s": "2",
           "hedge_verified": True, "hedge_ref": "hl-perp-hedge-0001", "residual_delta_frac": "0.02",
           "tick_lower": -600, "tick_upper": 600, "expected_fee_usd": "12.50", "expected_lvr_usd": "4.10", "gas_usd": "0.40"}
    req.update(over)
    return req


def pendle(**over):
    req = {"action": "BUY_PT", "protocol": "pendle", "contract": EVM_ADDR_2, "intent_key": "w51-pt-0001",
           "amount_usd": "750", "max_slippage_bp": "20", "deadline_s": "60", "telemetry_age_s": "1"}
    req.update(over)
    return req


def hlp(**over):
    req = {"action": "DEPOSIT", "protocol": "hlp_vault", "contract": EVM_ADDR_2, "intent_key": "w51-hlp-0001",
           "amount_usd": "500", "max_slippage_bp": "0", "deadline_s": "60", "telemetry_age_s": "1"}
    req.update(over)
    return req


def bundle(**over):
    req = {"source": "V1_ATOMIC_DEX_ARB", "chain": "hyperevm", "channel": "private_relay", "intent_key": "opp-hevm-0001",
           "target_block": 1_234_567, "safety_gates_passed": 8, "safety_gates_blocked": 0,
           "onchain_atomic_revert_check": True, "frontruns_user_tx": False, "pushes_oracle_source_price": False,
           "gross_profit_usd": "40.00", "gas_cost_usd": "0.35", "flashloan_fee_usd": "0.00", "builder_tip_usd": "6.00",
           "min_net_profit_usd": "5.00", "gas_wallet_balance_usd": "50", "min_gas_floor_usd": "10", "quote_age_s": "1"}
    req.update(over)
    return req


def _reasons(d) -> str:
    return " | ".join(d.reasons)


# ===================================================================================================== Decimal discipline
def test_decimal_inputs_exact_and_float_nan_inf_refused():
    assert to_decimal("0.1", "x") + to_decimal("0.2", "x") == Decimal("0.3")
    assert to_decimal(7, "x") == Decimal(7) and to_decimal(Decimal("1.50"), "x") == Decimal("1.5")
    for bad, code in ((0.1, "FLOAT_REFUSED"), (True, "BOOL_REFUSED"), (None, "MISSING"), ("NaN", "NON_FINITE"),
                      ("Infinity", "NON_FINITE"), ("-inf", "NON_FINITE"), ("1e", "NOT_A_NUMBER"), ("", "BAD_STRING"),
                      ([1], "BAD_TYPE"), ("9" * 65, "BAD_STRING")):
        with pytest.raises(FieldError, match=code):
            to_decimal(bad, "x")
    assert to_int("12", "t") == 12 and to_int(Decimal("-600"), "t") == -600
    with pytest.raises(FieldError, match="NOT_INTEGRAL"):
        to_int("1.5", "t")
    with pytest.raises(FieldError, match="FLOAT_REFUSED"):
        to_int(8.0, "t")


def test_float_money_fields_fail_closed_on_both_rails(tmp_path):
    d = _rail(tmp_path).evaluate(lending(amount_usd=1000.0))
    assert not d.allowed and "amount_usd:FLOAT_REFUSED" in d.reasons
    d = _rail(tmp_path).evaluate(lending(post_hf=1.8))
    assert not d.allowed and "post_hf:FLOAT_REFUSED" in d.reasons
    b = _coord(tmp_path).evaluate(bundle(builder_tip_usd=6.0))
    assert not b.allowed and "builder_tip_usd:FLOAT_REFUSED" in b.reasons
    b = _coord(tmp_path).evaluate(bundle(safety_gates_passed=8.0))
    assert not b.allowed and any("FLOAT_REFUSED" in r for r in b.reasons)


def test_modules_hold_no_float_literals_no_network_and_no_key_code():
    allowed_roots = {"__future__", "hashlib", "itertools", "json", "os", "re", "stat", "threading", "time",
                     "dataclasses", "decimal", "pathlib", "typing"}
    for rel in ("apex/live/defi_yield_clmm_exec.py", "apex/live/flashloan_mev_coordinator.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                roots.add((node.module or "").split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                assert node.module in ("fsutil", "defi_yield_clmm_exec"), (rel, node.module)
            assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), (rel, ast.unparse(node))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"float", "eval", "exec"}, (rel, ast.unparse(node))
        assert roots <= allowed_roots, (rel, roots - allowed_roots)
        assert "PRIVATE_KEY" not in src and "eth_sendRawTransaction" not in src and "sendBundle" not in src


def test_new_rails_are_not_live_reachable_and_say_so():
    from tests.test_live_reachability import compute_live_reachable

    reachable = compute_live_reachable(ROOT)
    for rel, mod in (("apex/live/defi_yield_clmm_exec.py", dx), ("apex/live/flashloan_mev_coordinator.py", fm)):
        assert rel not in reachable
        assert mod.LIVE_ORDER_CAPABLE is False and mod.EXECUTION_MODE == "DISARMED_LIVE_RAIL"


# ========================================================================================================= DeFi: arming
@pytest.mark.parametrize("make", [lending, clmm, pendle, hlp,
                                  lambda: lending(action="LOOP", protocol="morpho_blue", post_hf="2.10"),
                                  lambda: clmm(protocol="meteora_dlmm", contract=SOL_ADDR)])
def test_defi_disarmed_by_default_blocks_every_opening(tmp_path, monkeypatch, make):
    monkeypatch.delenv(dx.ARM_ENV, raising=False)
    t = RecordingTransport()
    rail = DefiYieldClmmRail(tmp_path / "j.json", transport=t, halt_path=tmp_path / "GLOBAL_HALT",
                             max_action_notional_usd="10000", notify=lambda _m: None)   # env=None -> os.environ
    d = rail.execute(make())
    assert not d.allowed and d.verdict == "REJECTED" and not d.handed_to_transport
    assert f"DISARMED:{dx.ARM_ENV}!=1" in d.reasons and d.gates["armed"] is False
    assert t.calls == []
    assert [e["kind"] for e in rail.journal.entries] == ["REJECTED"]


def test_defi_arm_flag_requires_exactly_one(tmp_path, monkeypatch):
    for raw in ("", "0", "true", "TRUE", "yes", "on", "2", "1.0", "01", " 1 ", "1\n", "\t1"):
        assert not dx.arm_flag_on(dx.ARM_ENV, {dx.ARM_ENV: raw}), repr(raw)
    assert dx.arm_flag_on(dx.ARM_ENV, {dx.ARM_ENV: "1"})
    assert not dx.arm_flag_on(dx.ARM_ENV, {})
    monkeypatch.setenv(dx.ARM_ENV, "1")
    rail = DefiYieldClmmRail(tmp_path / "j.json", halt_path=tmp_path / "GLOBAL_HALT", max_action_notional_usd="10000",
                             notify=lambda _m: None)
    assert rail.armed() and rail.evaluate(lending()).allowed


def test_defi_owner_cap_defaults_to_zero_and_caps_size(tmp_path):
    d = _rail(tmp_path, cap="0").evaluate(lending())
    assert not d.allowed and "OWNER_CAP_NOT_SET" in d.reasons
    d = _rail(tmp_path, cap="999.99").evaluate(lending())
    assert not d.allowed and any(r.startswith("AMOUNT_ABOVE_OWNER_CAP") for r in d.reasons)
    assert _rail(tmp_path, cap="1000").evaluate(lending()).allowed
    with pytest.raises(ValueError):
        _rail(tmp_path, cap="-1")
    with pytest.raises(FieldError):
        _rail(tmp_path, cap=1000.0)


def test_defi_armed_opening_reaches_only_the_noop_transport(tmp_path):
    rail = DefiYieldClmmRail(tmp_path / "j.json", env=DEFI_ARMED, halt_path=tmp_path / "GLOBAL_HALT",
                             max_action_notional_usd="10000", clock_ms=_clock(), notify=lambda _m: None)
    assert isinstance(rail.transport, DisarmedNoopTransport)
    for req in (lending(), clmm(), pendle(), hlp(), clmm(protocol="meteora_dlmm", contract=SOL_ADDR, intent_key="m-1"),
                lending(action="ROTATE_COLLATERAL", protocol="hyperlend", intent_key="rot-1"),
                lending(action="SUPPLY", post_hf="NO_DEBT", intent_key="nodebt-1")):
        d = rail.execute(req)
        assert d.allowed and d.verdict == "HANDED_TO_TRANSPORT" and d.handed_to_transport, _reasons(d)
        assert d.transport_result == {"status": "NOOP_DISARMED_TRANSPORT", "broadcast": False, "transport": "disarmed_noop"}
        assert d.intent["kind"] == "OPEN" and isinstance(d.intent["amount_usd"], str)
    assert len(rail.transport.calls) == 7
    assert [e["kind"] for e in rail.journal.entries] == ["INTENT", "RESULT"] * 7
    assert verify_journal_file(rail.journal.path) == (True, None, "OK")


# ================================================================================================= DeFi: entry gates
@pytest.mark.parametrize("protocol", ["compound_v3", "uniswap_v2", "AAVE_V2", "", None, "pendle "])
def test_unallowlisted_protocol_fails_closed(tmp_path, protocol):
    d = _rail(tmp_path).evaluate(lending(protocol=protocol))
    if protocol == "pendle ":   # normalised to an allowlisted protocol, but SUPPLY is not a Pendle action
        assert not d.allowed and "ACTION_NOT_SUPPORTED_FOR_PROTOCOL:SUPPLY@pendle" in d.reasons
    else:
        assert not d.allowed and any(r.startswith("PROTOCOL_NOT_ALLOWLISTED") for r in d.reasons)


@pytest.mark.parametrize("protocol,contract", [
    ("aave_v3", "0x123"), ("aave_v3", "0x" + "0" * 40), ("aave_v3", "aave.eth"), ("aave_v3", SOL_ADDR),
    ("aave_v3", "0x" + "g" * 40), ("aave_v3", None), ("meteora_dlmm", EVM_ADDR), ("meteora_dlmm", "0OIl" * 9),
])
def test_bad_contract_address_format_fails_closed(tmp_path, protocol, contract):
    req = clmm(protocol=protocol, contract=contract) if protocol == "meteora_dlmm" else lending(contract=contract)
    d = _rail(tmp_path).evaluate(req)
    assert not d.allowed and "BAD_CONTRACT_ADDRESS" in d.reasons


def test_contract_allowlist_pins_exact_addresses(tmp_path):
    rail = _rail(tmp_path, contract_allowlist={"aave_v3": [EVM_ADDR.upper().replace("0X", "0x")]})
    assert rail.evaluate(lending()).allowed                       # EVM match is case-insensitive
    d = rail.evaluate(lending(contract=EVM_ADDR_2))
    assert not d.allowed and "CONTRACT_NOT_ALLOWLISTED" in d.reasons
    with pytest.raises(ValueError):
        _rail(tmp_path, contract_allowlist={"compound_v3": [EVM_ADDR]})
    with pytest.raises(ValueError):
        _rail(tmp_path, contract_allowlist={"aave_v3": ["0x123"]})


@pytest.mark.parametrize("action,protocol", [("SUPPLY", "aave_v3"), ("BORROW", "morpho_blue"), ("LOOP", "hyperlend"),
                                             ("ROTATE_COLLATERAL", "aave_v3"), ("DEPOSIT", "morpho_blue")])
def test_post_health_factor_floor_is_1_50(tmp_path, action, protocol):
    rail = _rail(tmp_path)
    assert rail.evaluate(lending(action=action, protocol=protocol, post_hf="1.50")).allowed
    for hf in ("1.49", "1.4999999999", "0.9", "-1"):
        d = rail.evaluate(lending(action=action, protocol=protocol, post_hf=hf))
        assert not d.allowed and any(r.startswith("HF_BELOW_FLOOR") for r in d.reasons), hf
    for hf, code in ((None, "post_hf:MISSING"), ("NaN", "post_hf:NON_FINITE"), ("Infinity", "post_hf:NON_FINITE")):
        d = rail.evaluate(lending(action=action, protocol=protocol, post_hf=hf))
        assert not d.allowed and code in d.reasons


def test_no_debt_hf_only_for_actions_that_cannot_create_debt(tmp_path):
    rail = _rail(tmp_path)
    assert rail.evaluate(lending(post_hf="NO_DEBT")).allowed
    for action in ("BORROW", "LOOP"):
        d = rail.evaluate(lending(action=action, protocol="morpho_blue", post_hf="no_debt"))
        assert not d.allowed and f"HF_NO_DEBT_IMPOSSIBLE_FOR:{action}" in d.reasons


@pytest.mark.parametrize("protocol,contract", [("hyperswap_v3", EVM_ADDR), ("meteora_dlmm", SOL_ADDR)])
def test_unhedged_clmm_lp_never_opens(tmp_path, protocol, contract):
    rail = _rail(tmp_path)
    base = dict(protocol=protocol, contract=contract)
    assert rail.evaluate(clmm(**base)).allowed
    assert rail.evaluate(clmm(**base, residual_delta_frac="0.05")).allowed
    assert rail.evaluate(clmm(**base, residual_delta_frac="-0.05")).allowed
    assert rail.evaluate(clmm(**base, action="REBALANCE_RANGE")).allowed
    for over in ({"hedge_verified": False}, {"hedge_verified": "true"}, {"hedge_verified": 1}, {"hedge_verified": None},
                 {"residual_delta_frac": "0.0501"}, {"residual_delta_frac": "-0.06"}, {"residual_delta_frac": "NaN"},
                 {"residual_delta_frac": None}, {"hedge_ref": ""}, {"hedge_ref": None},
                 {"hedge_verified": False, "action": "REBALANCE_RANGE"}):
        d = rail.evaluate(clmm(**base, **over))
        assert not d.allowed and any(r.startswith("UNHEDGED_CLMM") for r in d.reasons), over


def test_clmm_ticks_and_lp_ev_gates(tmp_path):
    rail = _rail(tmp_path)
    for over in ({"tick_lower": 600, "tick_upper": 600}, {"tick_lower": 601, "tick_upper": 600},
                 {"tick_lower": -887273}, {"tick_upper": 887273}, {"tick_lower": "1.5"}, {"tick_upper": None}):
        d = rail.evaluate(clmm(**over))
        assert not d.allowed and any("TICK" in r.upper() for r in d.reasons), over
    d = rail.evaluate(clmm(expected_fee_usd="4.50", expected_lvr_usd="4.10", gas_usd="0.40"))   # EV exactly 0
    assert not d.allowed and "CLMM_NEGATIVE_EV:fee-lvr-gas=0.00" in d.reasons
    d = rail.evaluate(clmm(expected_lvr_usd="-1"))
    assert not d.allowed and "CLMM_NEGATIVE_COST" in d.reasons
    ok = rail.evaluate(clmm(expected_fee_usd="4.51", expected_lvr_usd="4.10", gas_usd="0.40"))
    assert ok.allowed and ok.intent["expected_net_ev_usd"] == "0.01"


def test_slippage_deadline_and_telemetry_fail_closed(tmp_path):
    rail = _rail(tmp_path)
    assert rail.evaluate(lending(max_slippage_bp="50")).allowed
    assert rail.evaluate(lending(max_slippage_bp="0")).allowed
    for s in ("50.01", "51", "500", "-1", None, "NaN"):
        d = rail.evaluate(lending(max_slippage_bp=s))
        assert not d.allowed and any(r.startswith(("SLIPPAGE", "max_slippage_bp")) for r in d.reasons), s
    for t in ("0", "-5", "3601", "Infinity", None):
        d = rail.evaluate(lending(deadline_s=t))
        assert not d.allowed and any(r.startswith(("BAD_DEADLINE", "deadline_s")) for r in d.reasons), t
    assert rail.evaluate(lending(deadline_s="3600")).allowed
    for a in ("30.001", "-1", None):
        d = rail.evaluate(lending(telemetry_age_s=a))
        assert not d.allowed and any(r.startswith(("STALE_TELEMETRY", "telemetry_age_s")) for r in d.reasons), a


def test_unknown_or_mismatched_action_fails_closed(tmp_path):
    rail = _rail(tmp_path)
    for action, protocol in (("SWAP", "aave_v3"), ("BORROW", "hlp_vault"), ("ADD_LIQUIDITY", "aave_v3"),
                             ("BUY_YT", "morpho_blue"), ("", "pendle"), (None, "pendle")):
        d = rail.evaluate(lending(action=action, protocol=protocol))
        assert not d.allowed and any(r.startswith(("ACTION_UNKNOWN", "ACTION_NOT_SUPPORTED")) for r in d.reasons)


# ===================================================================================== DeFi: reductions never blocked
@pytest.mark.parametrize("action", REDUCTIONS)
def test_risk_reductions_bypass_every_entry_block(tmp_path, action):
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    t = RecordingTransport()
    rail = _rail(tmp_path, env={}, cap="0", transport=t)        # disarmed, no cap, GLOBAL_HALT present
    req = {"action": action, "protocol": "compound_v3", "contract": "0xbad", "intent_key": f"emerg-{action}",
           "amount_usd": "NaN", "max_slippage_bp": "500", "post_hf": "1.01"}
    d = rail.execute(req)
    assert d.allowed and d.risk_reducing and d.verdict == "HANDED_TO_TRANSPORT" and d.handed_to_transport
    assert d.reasons == () and len(t.calls) == 1
    assert "DISARMED_REDUCTION_NOT_BLOCKED" in d.warnings
    assert "GLOBAL_HALT_ACTIVE_REDUCTION_NOT_BLOCKED" in d.warnings
    assert "DEADLINE_UNUSABLE_EMERGENCY_DEFAULT" in d.warnings and d.intent["deadline_s"] == "120"
    if action in ("HALT", "GLOBAL_HALT", "FLATTEN"):
        assert d.intent["kind"] in ("HALT", "FLATTEN") and d.intent["amount_usd"] == "MAX"
    else:
        assert d.intent["kind"] == "REDUCE" and d.intent["amount_usd"] == "MAX"
        assert "PROTOCOL_NOT_ALLOWLISTED_REDUCTION_NOT_BLOCKED" in d.warnings
        assert "SLIPPAGE_ABOVE_ENTRY_CAP_REDUCTION_NOT_BLOCKED" in d.warnings
        assert "POST_HF_BELOW_FLOOR_REDUCTION_NOT_BLOCKED" in d.warnings


def test_reduction_with_missing_intent_key_still_goes(tmp_path):
    t = RecordingTransport()
    d = _rail(tmp_path, env={}, transport=t).execute({"action": "repay", "protocol": "aave_v3", "contract": EVM_ADDR})
    assert d.allowed and d.handed_to_transport and "INTENT_KEY_MISSING_AUTO_ASSIGNED" in d.warnings
    assert re.fullmatch(r"0x[0-9a-f]{32}", d.cloid) and len(t.calls) == 1


def test_halt_latches_blocks_openings_and_reductions_still_pass(tmp_path):
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    assert rail.execute(lending(intent_key="pre-halt")).handed_to_transport
    assert rail.execute({"action": "GLOBAL_HALT", "intent_key": "halt-1"}).handed_to_transport
    d = rail.execute(lending(intent_key="post-halt"))
    assert not d.allowed and "GLOBAL_HALT_ACTIVE:HALT_LATCHED_IN_PROCESS" in d.reasons
    assert rail.execute({"action": "DELEVERAGE", "protocol": "morpho_blue", "contract": EVM_ADDR,
                         "intent_key": "dl-1", "amount_usd": "300", "deadline_s": "30"}).handed_to_transport
    rail.clear_halt_latch()
    assert rail.execute(lending(intent_key="after-clear")).handed_to_transport
    assert [c["kind"] for c in t.calls] == ["OPEN", "HALT", "REDUCE", "OPEN"]


def test_global_halt_flag_file_blocks_openings(tmp_path):
    rail = _rail(tmp_path)
    assert rail.evaluate(lending()).allowed
    (tmp_path / "GLOBAL_HALT").write_text("", encoding="utf-8")
    d = rail.evaluate(lending())
    assert not d.allowed and "GLOBAL_HALT_ACTIVE:GLOBAL_HALT_FLAG_PRESENT" in d.reasons
    (tmp_path / "GLOBAL_HALT").unlink()
    (tmp_path / "GLOBAL_HALT").mkdir()                         # any kind of entry at the flag path counts
    assert not rail.evaluate(lending()).allowed


# ============================================================================================ DeFi: idempotency & crash
def test_defi_cloid_is_deterministic_and_lookup_first(tmp_path):
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    a = rail.evaluate(lending())
    b = _rail(tmp_path / "other").evaluate(lending(amount_usd="900", max_slippage_bp="10"))
    assert a.cloid == b.cloid and re.fullmatch(r"0x[0-9a-f]{32}", a.cloid)
    assert rail.evaluate(lending(intent_key="w51-aave-0002")).cloid != a.cloid
    assert rail.evaluate(lending(contract=EVM_ADDR.upper().replace("0X", "0x"))).cloid == a.cloid
    first = rail.execute(lending())
    second = rail.execute(lending(amount_usd="900"))
    assert first.verdict == "HANDED_TO_TRANSPORT" and second.verdict == "DUPLICATE_LOOKUP_REQUIRED"
    assert not second.handed_to_transport and len(t.calls) == 1
    reduce1 = rail.execute({"action": "REPAY", "protocol": "aave_v3", "contract": EVM_ADDR, "intent_key": "r-1"})
    reduce2 = rail.execute({"action": "REPAY", "protocol": "aave_v3", "contract": EVM_ADDR, "intent_key": "r-1"})
    assert reduce1.handed_to_transport and reduce2.verdict == "DUPLICATE_LOOKUP_REQUIRED"   # no double repay
    h1 = rail.execute({"action": "FLATTEN", "intent_key": "f-1"})
    h2 = rail.execute({"action": "FLATTEN", "intent_key": "f-1"})
    assert h1.handed_to_transport and h2.handed_to_transport          # FLATTEN/HALT always re-send
    assert len(t.calls) == 4


def test_defi_transport_crash_journals_unknown_and_never_resends(tmp_path):
    t = RaisingTransport()
    rail = _rail(tmp_path, transport=t)
    d = rail.execute(lending())
    assert d.handed_to_transport and d.transport_result == {"status": "TRANSPORT_ERROR", "broadcast": "UNKNOWN",
                                                             "error": "RuntimeError"}
    assert "secret-token" not in json.dumps(rail.journal.entries)
    again = _rail(tmp_path, transport=t).execute(lending())          # restart: a fresh rail on the same journal
    assert again.verdict == "DUPLICATE_LOOKUP_REQUIRED" and t.calls == 1


def test_defi_crash_between_intent_and_result_is_a_lookup_not_a_resend(tmp_path):
    rail = _rail(tmp_path)
    d = rail.evaluate(lending())
    rail.journal.append("INTENT", d.cloid, d.intent)                  # the process died right after the write-ahead
    t = RecordingTransport()
    after = _rail(tmp_path, transport=t).execute(lending())
    assert after.verdict == "DUPLICATE_LOOKUP_REQUIRED" and t.calls == []


# ======================================================================================================= journal
def _tamper(path: Path, mutate) -> None:
    doc = json.loads(path.read_text(encoding="utf-8"))
    mutate(doc["entries"])
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_journal_tamper_detected_openings_blocked_reductions_pass(tmp_path):
    rail = _rail(tmp_path)
    rail.execute(lending())
    rail.execute(pendle())
    path = rail.journal.path
    assert verify_journal_file(path) == (True, None, "OK")

    _tamper(path, lambda es: es[0]["payload"].__setitem__("amount_usd", "999999"))
    assert verify_journal_file(path) == (False, 0, "HASH_MISMATCH")
    before = path.read_bytes()
    d = rail.execute(hlp())                                          # the running rail notices on its next write
    assert not d.allowed and d.verdict == "REJECTED" and "JOURNAL_TAMPERED" in d.reasons
    assert rail.journal.state == "TAMPERED" and path.read_bytes() == before     # evidence kept as found

    t = RecordingTransport()
    fresh = _rail(tmp_path, transport=t)                             # and so does a restart
    assert fresh.journal.state == "TAMPERED" and fresh.journal.detail == "HASH_MISMATCH@0"
    d = fresh.execute(hlp())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons and t.calls == []
    r = fresh.execute({"action": "WITHDRAW", "protocol": "hlp_vault", "contract": EVM_ADDR_2, "intent_key": "w-1"})
    assert r.handed_to_transport and "JOURNAL_TAMPERED_REDUCTION_NOT_BLOCKED" in r.warnings
    assert "LOOKUP_SKIPPED_UNTRUSTED_JOURNAL" in r.warnings and len(t.calls) == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("mutate,why", [
    (lambda es: es.pop(1), "SEQ_GAP"),
    (lambda es: es[1].__setitem__("prev_hash", "0" * 64), "PREV_HASH_MISMATCH"),
    (lambda es: es[2].__setitem__("hash", "f" * 64), "HASH_MISMATCH"),
    (lambda es: es[0].__setitem__("kind", "RESULT"), "HASH_MISMATCH"),
    (lambda es: es.reverse(), "SEQ_GAP"),
])
def test_journal_chain_catches_every_edit(tmp_path, mutate, why):
    rail = _rail(tmp_path)
    rail.execute(lending())
    rail.execute(pendle())
    _tamper(rail.journal.path, mutate)
    ok, _bad, reason = verify_journal_file(rail.journal.path)
    assert not ok and reason == why


def test_unreadable_journal_blocks_openings_and_bak_recovers(tmp_path):
    rail = _rail(tmp_path)
    rail.execute(lending())
    path = rail.journal.path
    good = path.read_bytes()
    path.write_bytes(b"\x00" * 64)                                   # power cut: main torn, .bak good
    rec = _rail(tmp_path)
    assert rec.journal.state == "OK" and rec.journal.detail == "RECOVERED_FROM_BAK"
    assert rec.execute(pendle()).handed_to_transport                 # the write repairs the main file
    assert verify_journal_file(path)[0] and rec.journal.detail == "OK"
    path.write_bytes(b"\x00" * 64)
    path.with_name(path.name + ".bak").write_bytes(b"{torn")
    t = RecordingTransport()
    bad = _rail(tmp_path, transport=t)
    assert bad.journal.state == "UNREADABLE"
    d = bad.execute(hlp())
    assert not d.allowed and "JOURNAL_UNREADABLE" in d.reasons and t.calls == []
    r = bad.execute({"action": "HALT", "intent_key": "h-1"})
    assert r.handed_to_transport and len(t.calls) == 1
    assert path.read_bytes() == b"\x00" * 64 != good                  # nothing written over the damaged file


# ============================================================================================ MEV coordinator: arming
def test_mev_disarmed_by_default_blocks_every_vector_and_bot(tmp_path, monkeypatch):
    monkeypatch.delenv(fm.ARM_ENV, raising=False)
    t = RecordingTransport()
    coord = FlashloanMevCoordinator(tmp_path / "j.json", transport=t, halt_path=tmp_path / "GLOBAL_HALT",
                                    notify=lambda _m: None)          # env=None -> os.environ
    assert not coord.armed()
    for i, source in enumerate(fm.FLASHLOAN_VECTORS + fm.STANDALONE_BOTS):
        chain = sorted(fm.SOURCE_CHAINS[source])[0]
        d = coord.submit_bundle(bundle(source=source, chain=chain, channel=CLMM_CHANNEL[chain], intent_key=f"o-{i}"))
        assert not d.allowed and d.verdict == "REJECTED" and f"DISARMED:{fm.ARM_ENV}!=1" in d.reasons
    assert t.calls == []
    for raw in ("", "0", "true", "yes", "2"):
        assert not fm.FlashloanMevCoordinator(tmp_path / "x.json", env={fm.ARM_ENV: raw}, halt_path=None).armed()


def test_mev_coverage_is_7_chains_6_vectors_11_bots():
    m = fm.coverage_matrix()
    assert m["chains"] == ["hyperevm", "ethereum", "arbitrum", "base", "optimism", "solana", "sui"]
    assert m["vectors"] == ["V1_ATOMIC_DEX_ARB", "V2_OEV_LIQUIDATION", "V3_PEG_MINT_REDEEM", "V4_ATOMIC_REFI_LOOP",
                            "V5_JIT_LIQUIDITY", "V6_CROSS_DOMAIN_SOLVER"]
    assert len(m["bots"]) == 11 and len(set(m["bots"])) == 11
    tree = ast.parse((ROOT / "apex" / "estate_full_telemetry_harvester.py").read_text(encoding="utf-8"))
    estate_bots = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.AnnAssign)
                       and isinstance(n.target, ast.Name) and n.target.id == "STANDALONE_BOT_DIRS")
    assert set(m["bots"]) == set(estate_bots)                        # same 11 as the estate harvester
    assert m["blocked_channels"] == ["public_mempool"] and m["required_safety_gates"] == 8
    for chain in m["chains"]:
        assert m["chain_channels"][chain] and "public_mempool" not in m["chain_channels"][chain]
        assert any(chain in cs for cs in m["source_chains"].values())


def test_mev_armed_every_vector_on_every_chain_and_every_bot_on_its_chains(tmp_path):
    coord = _coord(tmp_path)
    n = 0
    for source in fm.FLASHLOAN_VECTORS + fm.STANDALONE_BOTS:
        for chain in sorted(fm.SOURCE_CHAINS[source]):
            for channel in sorted(fm.CHAIN_CHANNELS[chain]):
                n += 1
                d = coord.evaluate(bundle(source=source, chain=chain, channel=channel, intent_key=f"k{n}"))
                assert d.allowed and not d.reasons, (source, chain, channel, _reasons(d))
                assert d.intent["expected_net_profit_usd"] == "33.65"
    assert n == 6 * 12 + 69                                          # 6 vectors x 12 (chain, channel) + the 11 bots' 69
    for chain in fm.CHAINS:                                          # one real hand-over per chain to the no-op transport
        d = coord.submit_bundle(bundle(chain=chain, channel=CLMM_CHANNEL[chain], intent_key=f"s-{chain}"))
        assert d.verdict == "HANDED_TO_TRANSPORT" and d.handed_to_transport, _reasons(d)
        assert d.transport_result["status"] == "NOOP_DISARMED_TRANSPORT" and d.transport_result["broadcast"] is False
    assert len(coord.transport.calls) == 7 and verify_journal_file(coord.journal.path)[0]


# ======================================================================================= MEV coordinator: hard gates
@pytest.mark.parametrize("chain", fm.CHAINS)
def test_public_mempool_is_unconditionally_blocked(tmp_path, chain):
    coord = _coord(tmp_path)
    for ch in ("public_mempool", " PUBLIC_MEMPOOL ", "Public_Mempool"):
        d = coord.submit_bundle(bundle(chain=chain, channel=ch))
        assert not d.allowed and "PUBLIC_MEMPOOL_BLOCKED" in d.reasons and d.gates["not_public_mempool"] is False
    assert coord.transport.calls == []


def test_channel_must_be_private_and_fit_the_chain(tmp_path):
    coord = _coord(tmp_path)
    for chain, ch in (("ethereum", "jito_bundle"), ("solana", "private_relay"), ("base", "atomic_ptb"),
                      ("sui", "oev_auction")):
        d = coord.evaluate(bundle(chain=chain, channel=ch))
        assert not d.allowed and f"CHANNEL_CHAIN_MISMATCH:{ch}@{chain}" in d.reasons
    for ch in ("flashbots_public", "", None, "mempool"):
        d = coord.evaluate(bundle(channel=ch))
        assert not d.allowed and any(r.startswith("CHANNEL_UNKNOWN") for r in d.reasons)


@pytest.mark.parametrize("passed,blocked", [(7, 0), (8, 1), (9, 0), (0, 0), (8, -1), ("7", "0"), (None, 0), (8, None),
                                            (True, 0)])
def test_fewer_than_8_of_8_safety_gates_blocks(tmp_path, passed, blocked):
    d = _coord(tmp_path).evaluate(bundle(safety_gates_passed=passed, safety_gates_blocked=blocked))
    assert not d.allowed and any(r.startswith("SAFETY_GATES") for r in d.reasons)


def test_eight_of_eight_as_exact_strings_passes(tmp_path):
    assert _coord(tmp_path).evaluate(bundle(safety_gates_passed="8", safety_gates_blocked="0")).allowed


@pytest.mark.parametrize("val", [False, None, "true", 1, "True"])
def test_atomic_revert_check_must_be_true(tmp_path, val):
    d = _coord(tmp_path).evaluate(bundle(onchain_atomic_revert_check=val))
    assert not d.allowed and "ATOMIC_REVERT_CHECK_NOT_TRUE" in d.reasons


def test_gas_floor_breach_blocks(tmp_path):
    coord = _coord(tmp_path)
    d = coord.evaluate(bundle(gas_wallet_balance_usd="9.99"))
    assert not d.allowed and "GAS_FLOOR_BREACH:9.99<10" in d.reasons
    d = coord.evaluate(bundle(gas_wallet_balance_usd="10.20"))            # 10.20 - 0.35 gas < 10 floor
    assert not d.allowed and any(r.startswith("GAS_FLOOR_BREACH_AFTER_BUNDLE") for r in d.reasons)
    assert coord.evaluate(bundle(gas_wallet_balance_usd="10.35")).allowed
    for over, code in (({"min_gas_floor_usd": "0"}, "GAS_FLOOR_NOT_POSITIVE"),
                       ({"gas_wallet_balance_usd": None}, "gas_wallet_balance_usd:MISSING"),
                       ({"gas_wallet_balance_usd": "NaN"}, "gas_wallet_balance_usd:NON_FINITE")):
        d = coord.evaluate(bundle(**over))
        assert not d.allowed and code in d.reasons


def test_net_profit_is_exact_decimal_after_gas_fee_and_tip(tmp_path):
    coord = _coord(tmp_path)
    at_min = dict(gross_profit_usd="10.30", gas_cost_usd="0.10", flashloan_fee_usd="0.10", builder_tip_usd="5.10",
                  min_net_profit_usd="5.00")
    d = coord.evaluate(bundle(**at_min))                                   # net == min exactly: not strictly above
    assert not d.allowed and "NET_PROFIT_NOT_ABOVE_MIN:5.00<=5.00" in d.reasons
    ok = coord.evaluate(bundle(**{**at_min, "gross_profit_usd": "10.31"}))
    assert ok.allowed and ok.intent["expected_net_profit_usd"] == "5.01"
    d = coord.evaluate(bundle(**{**at_min, "gross_profit_usd": "10.31", "expected_net_profit_usd": "5.02"}))
    assert not d.allowed and "NET_PROFIT_CLAIM_MISMATCH:5.02!=5.01" in d.reasons
    assert coord.evaluate(bundle(**{**at_min, "gross_profit_usd": "10.31", "expected_net_profit_usd": "5.010"})).allowed
    for over in ({"gas_cost_usd": "-1"}, {"builder_tip_usd": "-0.01"}, {"min_net_profit_usd": "-5"},
                 {"flashloan_fee_usd": "-0.5"}):
        d = coord.evaluate(bundle(**over))
        assert not d.allowed and "NEGATIVE_COST_OR_MIN" in d.reasons
    d = coord.evaluate(bundle(builder_tip_usd="40.00"))
    assert not d.allowed and any(r.startswith("NET_PROFIT_NOT_ABOVE_MIN") for r in d.reasons)


def test_hard_line_1_declarations_are_mandatory(tmp_path):
    coord = _coord(tmp_path)
    for over in ({"frontruns_user_tx": True}, {"frontruns_user_tx": None}, {"frontruns_user_tx": 0},
                 {"pushes_oracle_source_price": True}, {"pushes_oracle_source_price": None}):
        d = coord.evaluate(bundle(**over))
        assert not d.allowed and any(r.startswith("HARD_LINE_1") for r in d.reasons), over


def test_source_chain_quote_and_identity_gates(tmp_path):
    coord = _coord(tmp_path)
    for over, prefix in (({"source": "sol_jito_bot", "chain": "ethereum"}, "SOURCE_NOT_ON_CHAIN"),
                         ({"source": "sui_mev_bot", "chain": "solana", "channel": "jito_bundle"}, "SOURCE_NOT_ON_CHAIN"),
                         ({"source": "sandwich_bot"}, "SOURCE_UNKNOWN"), ({"chain": "polygon"}, "CHAIN_UNKNOWN"),
                         ({"quote_age_s": "5.01"}, "STALE_QUOTE"), ({"quote_age_s": None}, "quote_age_s:MISSING"),
                         ({"intent_key": "bad key with spaces"}, "intent_key:BAD_REF"),
                         ({"target_block": -1}, "target_block:NEGATIVE"), ({"target_block": "x"}, "target_block")):
        d = coord.evaluate(bundle(**over))
        assert not d.allowed and any(r.startswith(prefix) for r in d.reasons), (over, d.reasons)


# ======================================================================== MEV coordinator: halt, cancel, idempotency
def test_global_halt_flag_blocks_new_bundles(tmp_path):
    coord = _coord(tmp_path)
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    d = coord.submit_bundle(bundle())
    assert not d.allowed and "GLOBAL_HALT_ACTIVE:GLOBAL_HALT_FLAG_PRESENT" in d.reasons
    assert coord.transport.calls == []


def test_halt_all_latches_writes_flag_and_is_never_blocked(tmp_path):
    t = RecordingTransport()
    env: dict = {}
    coord = _coord(tmp_path, env=env, transport=t)                         # disarmed: halt still goes
    h = coord.halt_all("operator panic")
    assert h.allowed and h.kind == "HALT" and h.handed_to_transport and h.warnings == ()
    flag = json.loads((tmp_path / "GLOBAL_HALT").read_text(encoding="utf-8"))
    assert flag["marker"] == "GLOBAL_HALT" and flag["source"] == fm.RAIL_ID
    assert not (tmp_path / "GLOBAL_HALT.bak").exists()
    env.update(MEV_ARMED)
    d = coord.submit_bundle(bundle())
    assert not d.allowed and "GLOBAL_HALT_ACTIVE:HALT_LATCHED_IN_PROCESS" in d.reasons
    (tmp_path / "GLOBAL_HALT").unlink()
    coord.clear_halt_latch()
    assert coord.submit_bundle(bundle()).handed_to_transport
    assert [c["kind"] for c in t.calls] == ["HALT", "BUNDLE"]


def test_halt_latch_holds_when_flag_cannot_be_written(tmp_path):
    (tmp_path / "not_a_dir").write_text("", encoding="utf-8")       # the flag's parent is a file: the write must fail
    coord = FlashloanMevCoordinator(tmp_path / "j.json", transport=RecordingTransport(), env=MEV_ARMED,
                                    halt_path=tmp_path / "not_a_dir" / "GLOBAL_HALT", notify=lambda _m: None)
    assert coord.evaluate(bundle()).allowed
    h = coord.halt_all("disk trouble")
    assert h.handed_to_transport and any(w.startswith("GLOBAL_HALT_FLAG_WRITE_FAILED") for w in h.warnings)
    assert coord.halted() == (True, "HALT_LATCHED_IN_PROCESS")
    assert not coord.evaluate(bundle()).allowed


def _halt_on_journal_write(flag: Path):
    """A clock that raises GLOBAL_HALT the moment the journal stamps its first entry (the write-ahead INTENT)."""
    tick = itertools.count(1_764_633_600_000)

    def clock() -> int:
        flag.write_text("{}", encoding="utf-8")
        return next(tick)

    return clock


def test_halt_landing_after_write_ahead_aborts_the_bundle(tmp_path):
    coord = FlashloanMevCoordinator(tmp_path / "j.json", transport=RecordingTransport(), env=MEV_ARMED,
                                    halt_path=tmp_path / "GLOBAL_HALT", notify=lambda _m: None,
                                    clock_ms=_halt_on_journal_write(tmp_path / "GLOBAL_HALT"))
    d = coord.submit_bundle(bundle())
    assert d.verdict == "ABORTED_HALT" and not d.handed_to_transport and coord.transport.calls == []
    assert [e["kind"] for e in coord.journal.entries] == ["INTENT", "RESULT"]
    assert coord.journal.entries[-1]["payload"]["status"] == "ABORTED_HALT"


def test_cancel_is_never_blocked(tmp_path):
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    t = RecordingTransport()
    coord = _coord(tmp_path, env={}, transport=t)
    for bid in ("b-" + "1" * 32, "", None):
        c = coord.cancel_bundle(bid, "superseded")
        assert c.allowed and c.kind == "CANCEL" and c.handed_to_transport
    assert [x["bundle_id"] for x in t.calls] == ["b-" + "1" * 32, "UNKNOWN_BUNDLE", "UNKNOWN_BUNDLE"]


def test_bundle_id_is_deterministic_and_lookup_first(tmp_path):
    t = RecordingTransport()
    coord = _coord(tmp_path, transport=t)
    a = coord.evaluate(bundle())
    assert re.fullmatch(r"b-[0-9a-f]{32}", a.bundle_id) and a.cloid == a.bundle_id
    assert a.bundle_id == fm.bundle_id_for("V1_ATOMIC_DEX_ARB", "hyperevm", "opp-hevm-0001", 1_234_567)
    assert coord.evaluate(bundle(channel="oev_auction", builder_tip_usd="7")).bundle_id == a.bundle_id
    assert coord.evaluate(bundle(target_block=1_234_568)).bundle_id != a.bundle_id
    assert coord.evaluate(bundle(source="keepers_evm")).bundle_id != a.bundle_id
    first = coord.submit_bundle(bundle())
    second = coord.submit_bundle(bundle(builder_tip_usd="7"))
    restart = _coord(tmp_path, transport=t).submit_bundle(bundle())
    assert first.verdict == "HANDED_TO_TRANSPORT"
    assert second.verdict == restart.verdict == "DUPLICATE_LOOKUP_REQUIRED"
    assert len(t.calls) == 1


def test_cancelled_bundle_id_is_never_sent(tmp_path):
    t = RecordingTransport()
    coord = _coord(tmp_path, transport=t)
    bid = coord.evaluate(bundle(intent_key="later")).bundle_id
    coord.cancel_bundle(bid, "cancel before send")
    d = coord.submit_bundle(bundle(intent_key="later"))
    assert d.verdict == "DUPLICATE_LOOKUP_REQUIRED" and [c["kind"] for c in t.calls] == ["CANCEL"]


def test_mev_transport_crash_is_unknown_and_not_resent(tmp_path):
    t = RaisingTransport()
    d = _coord(tmp_path, transport=t).submit_bundle(bundle())
    assert d.transport_result == {"status": "TRANSPORT_ERROR", "broadcast": "UNKNOWN", "error": "RuntimeError"}
    assert _coord(tmp_path, transport=t).submit_bundle(bundle()).verdict == "DUPLICATE_LOOKUP_REQUIRED"
    assert t.calls == 1


def test_mev_journal_tamper_blocks_bundles_but_not_cancel_or_halt(tmp_path):
    coord = _coord(tmp_path)
    coord.submit_bundle(bundle())
    coord.submit_bundle(bundle(intent_key="opp-2"))
    _tamper(coord.journal.path, lambda es: es[1]["payload"].__setitem__("status", "LANDED"))
    assert verify_journal_file(coord.journal.path) == (False, 1, "HASH_MISMATCH")
    t = RecordingTransport()
    fresh = _coord(tmp_path, transport=t)
    d = fresh.submit_bundle(bundle(intent_key="opp-3"))
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons
    assert fresh.cancel_bundle("b-" + "2" * 32).handed_to_transport
    assert fresh.halt_all("tamper").handed_to_transport
    assert [c["kind"] for c in t.calls] == ["CANCEL", "HALT"]


# ===================================================================================================== property tests
def test_property_mev_allowed_iff_every_gate_holds(tmp_path):
    rnd = random.Random(51)
    env: dict = {}
    coord = FlashloanMevCoordinator(tmp_path / "p.json", env=env, halt_path=tmp_path / "GLOBAL_HALT",
                                    notify=lambda _m: None)
    flag = tmp_path / "GLOBAL_HALT"
    for i in range(400):
        armed, halted = rnd.random() < 0.7, rnd.random() < 0.2
        channel = rnd.choice(["private_relay", "private_relay", "oev_auction", "public_mempool", "jito_bundle"])
        passed, blocked = rnd.choice([8, 8, 8, 7]), rnd.choice([0, 0, 0, 1])
        revert, frontrun = rnd.random() < 0.85, rnd.random() < 0.1
        bal, tip = rnd.choice(["50", "50", "9"]), rnd.choice(["6.00", "6.00", "40.00"])
        env.clear()
        if armed:
            env[fm.ARM_ENV] = "1"
        if halted:
            flag.write_text("", encoding="utf-8")
        elif flag.exists():
            flag.unlink()
        d = coord.evaluate(bundle(channel=channel, safety_gates_passed=passed, safety_gates_blocked=blocked,
                                  onchain_atomic_revert_check=revert, frontruns_user_tx=frontrun,
                                  gas_wallet_balance_usd=bal, builder_tip_usd=tip, intent_key=f"p{i}"))
        expect = (armed and not halted and channel in ("private_relay", "oev_auction") and passed == 8
                  and blocked == 0 and revert and not frontrun and bal == "50" and tip == "6.00")
        assert d.allowed is expect, (i, d.reasons)
        assert (d.allowed and not d.reasons) or (not d.allowed and d.reasons)


def test_property_defi_allowed_iff_every_gate_holds(tmp_path):
    rnd = random.Random(513)
    env: dict = {}
    rail = DefiYieldClmmRail(tmp_path / "p.json", env=env, halt_path=tmp_path / "GLOBAL_HALT",
                             max_action_notional_usd="10000", notify=lambda _m: None)
    flag = tmp_path / "GLOBAL_HALT"
    for i in range(400):
        armed, halted = rnd.random() < 0.7, rnd.random() < 0.2
        proto = rnd.choice(["aave_v3", "morpho_blue", "hyperlend", "compound_v3"])
        hf, slip = rnd.choice(["1.50", "2.4", "1.49"]), rnd.choice(["50", "10", "50.5"])
        deadline, age = rnd.choice(["60", "3600", "0"]), rnd.choice(["0", "30", "30.5"])
        env.clear()
        if armed:
            env[dx.ARM_ENV] = "1"
        if halted:
            flag.write_text("", encoding="utf-8")
        elif flag.exists():
            flag.unlink()
        d = rail.evaluate(lending(protocol=proto, post_hf=hf, max_slippage_bp=slip, deadline_s=deadline,
                                  telemetry_age_s=age, intent_key=f"q{i}"))
        expect = (armed and not halted and proto != "compound_v3" and hf != "1.49" and slip != "50.5"
                  and deadline != "0" and age != "30.5")
        assert d.allowed is expect, (i, d.reasons)
        red = rail.evaluate({"action": rnd.choice(REDUCTIONS), "protocol": proto, "post_hf": hf,
                             "max_slippage_bp": slip, "deadline_s": deadline})
        assert red.allowed and red.risk_reducing and red.reasons == ()


# ============================================================ external review of PR #450 (f72ce9ef): one test per finding
def _widen_race_windows(journal, monkeypatch, delay: float = 0.05) -> None:
    """Model a preemption right after a lookup returns (the TOCTOU gap between a separate lookup and the write-ahead)
    and a slow disk inside the locked write. A send path whose lookup is not under the same lock as its write-ahead
    double-sends under this; append_if_absent does not call lookup() at all, so it is unaffected."""
    orig_lookup, orig_disk = journal.lookup, journal._disk_matches_memory

    def slow_lookup(*a, **k):
        out = orig_lookup(*a, **k)
        time.sleep(delay)
        return out

    def slow_disk():
        time.sleep(delay / 5)
        return orig_disk()

    monkeypatch.setattr(journal, "lookup", slow_lookup)
    monkeypatch.setattr(journal, "_disk_matches_memory", slow_disk)


def _run_threads(n: int, fn):
    barrier = threading.Barrier(n)
    out: list = [None] * n

    def worker(i: int) -> None:
        barrier.wait()
        out[i] = fn(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert all(o is not None for o in out)
    return out


def _link_or_skip(target: Path, link: Path, is_dir: bool) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
        return
    except (OSError, NotImplementedError):
        pass
    if is_dir and os.name == "nt":
        import _winapi
        try:
            _winapi.CreateJunction(str(target), str(link))
            return
        except OSError:
            pass
    pytest.skip("this machine cannot create a symlink or junction here")


def _repay(**over):
    req = {"action": "REPAY", "protocol": "aave_v3", "contract": EVM_ADDR, "amount_usd": "100"}
    req.update(over)
    return req


# ---------------------------------------------------------------------------------------------------------- P0-1
@pytest.mark.parametrize("body", [b"null", b"[]", b"0", b'"x"', b"{}"])
def test_p0_1_null_or_non_journal_json_is_tampered_never_a_fresh_journal(tmp_path, body):
    path = tmp_path / "defi_journal.json"
    path.write_bytes(body)
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    assert rail.journal.state == "TAMPERED", rail.journal.detail
    d = rail.execute(lending())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons and t.calls == []
    assert rail.execute(_repay(intent_key="r-1")).handed_to_transport          # reductions still go
    assert path.read_bytes() == body                                            # never overwritten
    assert not verify_journal_file(path)[0]


def test_p0_1_null_written_under_a_fresh_running_rail_is_never_overwritten(tmp_path):
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)                                         # NEW: no file, no entries yet
    rail.journal.path.write_bytes(b"null")
    d = rail.execute(lending())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons and t.calls == []
    assert rail.journal.path.read_bytes() == b"null" and rail.journal.state == "TAMPERED"


def test_p0_1_null_bak_with_main_missing_is_tampered(tmp_path):
    (tmp_path / "defi_journal.json.bak").write_bytes(b"null")
    rail = _rail(tmp_path)
    assert rail.journal.state == "TAMPERED" and rail.journal.detail == "NOT_A_JOURNAL"


# ---------------------------------------------------------------------------------------------------------- P0-2
def test_p0_2_trailing_newline_never_passes_address_or_ref_checks(tmp_path):
    zero_nl = "0x" + "0" * 40 + "\n"
    for proto, addr in (("aave_v3", zero_nl), ("aave_v3", EVM_ADDR + "\n"), ("aave_v3", EVM_ADDR + "\r"),
                        ("meteora_dlmm", SOL_ADDR + "\n"), ("aave_v3", "\n" + EVM_ADDR)):
        assert not dx.valid_contract_address(proto, addr), repr(addr)
    for key in ("w51-aave-0001\n", "k\r", "\tk", "k\x00", "k\n\n"):
        with pytest.raises(FieldError, match="BAD_REF"):
            dx.check_ref(key, "intent_key")
    rail = _rail(tmp_path)
    d = rail.evaluate(lending(contract=zero_nl))
    assert not d.allowed and "BAD_CONTRACT_ADDRESS" in d.reasons
    d = rail.evaluate(lending(intent_key="w51-aave-0001\n"))
    assert not d.allowed and "intent_key:BAD_REF" in d.reasons
    b = _coord(tmp_path).evaluate(bundle(intent_key="opp-hevm-0001\n"))
    assert not b.allowed and "intent_key:BAD_REF" in b.reasons


def test_p0_2_newline_variant_of_a_reduction_dedups_instead_of_double_sending(tmp_path):
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    a = rail.execute(_repay(intent_key="r-1"))
    b = rail.execute(_repay(intent_key="r-1\n", contract=EVM_ADDR + "\n"))
    assert a.handed_to_transport and a.cloid == b.cloid
    assert b.verdict == "DUPLICATE_LOOKUP_REQUIRED" and len(t.calls) == 1


# ---------------------------------------------------------------------------------------------------------- P1-1
@pytest.mark.parametrize("raw", [" 1 ", "1\n", "\t1", "1 ", " 1", "\n1"])
def test_p1_1_arm_flag_must_be_exactly_the_string_1(tmp_path, raw):
    assert not dx.arm_flag_on(dx.ARM_ENV, {dx.ARM_ENV: raw})
    rail = _rail(tmp_path, env={dx.ARM_ENV: raw})
    assert not rail.armed() and f"DISARMED:{dx.ARM_ENV}!=1" in rail.evaluate(lending()).reasons
    coord = _coord(tmp_path, env={fm.ARM_ENV: raw})
    assert not coord.armed() and f"DISARMED:{fm.ARM_ENV}!=1" in coord.evaluate(bundle()).reasons


# ---------------------------------------------------------------------------------------------------------- P1-2
def test_p1_2_decimal_and_int_inputs_are_bounded():
    for bad in ("1e19", "-1e19", "1e-19", "1e999999", "-9e999999", "1e999999999", Decimal("1" * 41), 10 ** 40,
                10 ** 5000, "0.0000000000000000001", "0.1234567890123456789"):
        with pytest.raises(FieldError, match="OUT_OF_RANGE|TOO_PRECISE"):
            to_decimal(bad, "x")
    assert to_decimal("1e18", "x") == Decimal("1e18")
    assert to_decimal("0.000000000000000001", "x") == Decimal("1e-18")
    assert to_decimal("1.000000000000000000000", "x") == Decimal(1)           # trailing zeros normalised, not refused
    assert to_decimal("0E-100000", "x") == 0
    for bad in (10 ** 19, -(10 ** 19), 10 ** 5000, "1e5000", "1e19", Decimal("1e19")):
        with pytest.raises(FieldError, match="OUT_OF_RANGE"):
            to_int(bad, "t")
    assert to_int(10 ** 18, "t") == 10 ** 18 and to_int("-1e18", "t") == -(10 ** 18)


def test_p1_2_huge_inputs_reject_instead_of_raising_or_hanging(tmp_path):
    coord = _coord(tmp_path)
    d = coord.evaluate(bundle(safety_gates_passed=10 ** 5000))              # was a 5000-digit int in an f-string
    assert not d.allowed and "SAFETY_GATES:safety_gates_passed:OUT_OF_RANGE" in d.reasons
    d = coord.evaluate(bundle(gross_profit_usd="-9e999999", gas_cost_usd="9e999999"))   # was decimal.Overflow
    assert not d.allowed and "gross_profit_usd:OUT_OF_RANGE" in d.reasons
    d = coord.evaluate(bundle(target_block="1e5000"))
    assert not d.allowed and "target_block:OUT_OF_RANGE" in d.reasons
    d = _rail(tmp_path).evaluate(clmm(tick_lower="-1e5000"))
    assert not d.allowed and "tick_lower:OUT_OF_RANGE" in d.reasons


def test_p1_2_gas_floor_after_bundle_is_exact_beyond_28_digits(tmp_path):
    coord = _coord(tmp_path)
    x = "123456789012345678"                       # 18 integer digits + 18 decimals: 36 digits, past the default 28
    d = coord.evaluate(bundle(gas_wallet_balance_usd=x + ".000000000000000002", gas_cost_usd="0.000000000000000003",
                              min_gas_floor_usd=x))
    assert not d.allowed and any(r.startswith("GAS_FLOOR_BREACH_AFTER_BUNDLE") for r in d.reasons)
    ok = coord.evaluate(bundle(gas_wallet_balance_usd=x + ".000000000000000003", gas_cost_usd="0.000000000000000003",
                               min_gas_floor_usd=x))
    assert ok.allowed and ok.intent["expected_net_profit_usd"] == "33.999999999999999997"


# ---------------------------------------------------------------------------------------------------------- P1-3
def test_p1_3_concurrent_same_opening_is_handed_over_exactly_once(tmp_path, monkeypatch):
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    _widen_race_windows(rail.journal, monkeypatch)
    out = _run_threads(6, lambda _i: rail.execute(lending()))
    assert sorted(d.verdict for d in out) == ["DUPLICATE_LOOKUP_REQUIRED"] * 5 + ["HANDED_TO_TRANSPORT"]
    assert len(t.calls) == 1
    assert [e["kind"] for e in rail.journal.entries] == ["INTENT", "RESULT"]


def test_p1_3_concurrent_same_bundle_is_handed_over_exactly_once(tmp_path, monkeypatch):
    t = RecordingTransport()
    coord = _coord(tmp_path, transport=t)
    _widen_race_windows(coord.journal, monkeypatch)
    out = _run_threads(6, lambda _i: coord.submit_bundle(bundle()))
    assert sorted(d.verdict for d in out) == ["DUPLICATE_LOOKUP_REQUIRED"] * 5 + ["HANDED_TO_TRANSPORT"]
    assert len(t.calls) == 1


def test_p1_3_cancel_racing_a_submit_never_lets_a_cancelled_id_out(tmp_path, monkeypatch):
    t = RecordingTransport()
    coord = _coord(tmp_path, transport=t)
    _widen_race_windows(coord.journal, monkeypatch)

    def cancel_a_moment_later(bid):
        time.sleep(0.01)                             # lands inside a separate lookup's gap, if the send path has one
        return coord.cancel_bundle(bid)

    for k in range(4):
        req = bundle(intent_key=f"race-{k}")
        bid = coord.evaluate(req).bundle_id
        out = _run_threads(2, lambda i: cancel_a_moment_later(bid) if i == 0 else coord.submit_bundle(req))
        kinds = [e["kind"] for e in coord.journal.entries if e["ref"] == bid]
        sent = [c for c in t.calls if c.get("bundle_id") == bid and c["kind"] == "BUNDLE"]
        if kinds[0] == "CANCEL_INTENT":                 # cancel won the lock: the submit must see it
            assert "INTENT" not in kinds and out[1].verdict == "DUPLICATE_LOOKUP_REQUIRED" and sent == []
        else:                                          # submit won: it was sent before the cancel existed
            assert kinds[0] == "INTENT" and len(sent) == 1


# ---------------------------------------------------------------------------------------------------------- P1-4
def test_p1_4_same_ms_auto_keys_on_the_same_pool_never_collide(tmp_path):
    t = RecordingTransport()
    rail = DefiYieldClmmRail(tmp_path / "j.json", transport=t, env={}, halt_path=tmp_path / "GLOBAL_HALT",
                             clock_ms=lambda: 1_764_633_600_000, notify=lambda _m: None)   # frozen clock
    a, b = rail.execute(_repay()), rail.execute(_repay())
    assert a.handed_to_transport and b.handed_to_transport and a.cloid != b.cloid and len(t.calls) == 2
    assert a.intent["intent_key"] == "auto-REPAY-1764633600000-1"
    assert b.intent["intent_key"] == "auto-REPAY-1764633600000-2"
    out = _run_threads(4, lambda _i: rail.execute(_repay(action="DELEVERAGE")))
    assert len({d.cloid for d in out}) == 4 and all(d.handed_to_transport for d in out)


# ---------------------------------------------------------------------------------------------------------- P1-5
def test_p1_5_corrupt_journal_never_calls_the_blocking_popup(tmp_path, monkeypatch):
    popups: list = []
    fake = types.ModuleType("apex.hl_status")
    fake.popup = lambda msg, *a, **k: popups.append(msg)
    monkeypatch.setitem(sys.modules, "apex.hl_status", fake)
    path = tmp_path / "j.json"
    path.write_bytes(b"\x00" * 16)
    path.with_name("j.json.bak").write_bytes(b"{torn")
    t = RecordingTransport()
    rail = DefiYieldClmmRail(path, transport=t, env={}, halt_path=tmp_path / "GLOBAL_HALT")     # no notify given
    assert rail.journal.state == "UNREADABLE"
    assert rail.execute(_repay()).handed_to_transport
    coord = FlashloanMevCoordinator(path, transport=t, env={}, halt_path=tmp_path / "GLOBAL_HALT")
    assert coord.halt_all("corrupt journal").handed_to_transport
    assert popups == []
    told: list = []
    dx.HashChainJournal(path, notify=told.append)                          # an explicit notifier is still told
    assert len(told) == 1 and "UNREADABLE" in told[0]


# ---------------------------------------------------------------------------------------------------------- P1-6
def test_p1_6_journal_or_bak_that_is_not_a_regular_file_is_tampered(tmp_path):
    (tmp_path / "defi_journal.json").mkdir()
    t = RecordingTransport()
    rail = _rail(tmp_path, transport=t)
    assert rail.journal.state == "TAMPERED" and rail.journal.detail == "NON_REGULAR_FILE"
    assert not rail.execute(lending()).allowed and rail.execute(_repay()).handed_to_transport
    assert verify_journal_file(tmp_path / "defi_journal.json") == (False, None, "NON_REGULAR_FILE")
    other = tmp_path / "b"
    (other / "defi_journal.json.bak").mkdir(parents=True)
    assert _rail(other).journal.detail == "NON_REGULAR_FILE"


@pytest.mark.parametrize("which", ["main", "bak"])
def test_p1_6_symlinked_journal_or_bak_is_tampered(tmp_path, which):
    src = _rail(tmp_path / "src")
    src.execute(lending())
    real = src.journal.path
    target = tmp_path / ("defi_journal.json" if which == "main" else "defi_journal.json.bak")
    _link_or_skip(real, target, False)
    rail = _rail(tmp_path)
    assert rail.journal.state == "TAMPERED" and rail.journal.detail == "SYMLINK_FORBIDDEN"
    assert not rail.execute(lending()).allowed


def test_p1_6_parent_swapped_for_a_link_after_start_is_tampered(tmp_path):
    jdir = tmp_path / "jdir"
    rail = _rail(jdir)
    assert rail.execute(lending()).handed_to_transport
    real = tmp_path / "jdir_real"
    jdir.rename(real)
    _link_or_skip(real, jdir, True)
    d = rail.execute(pendle())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons
    assert verify_journal_file(rail.journal.path) == (False, None, "SYMLINK_PARENT_FORBIDDEN")


def test_p1_6_main_damaged_or_deleted_while_running_is_tampered_not_overwritten(tmp_path):
    rail = _rail(tmp_path)
    rail.execute(lending())
    path = rail.journal.path
    path.write_bytes(b"\x00" * 32)                 # .bak still good: a silent fallback would overwrite the evidence
    d = rail.execute(pendle())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons and path.read_bytes() == b"\x00" * 32
    other = _rail(tmp_path / "o")
    other.execute(lending())
    other.journal.path.unlink()
    d = other.execute(pendle())
    assert not d.allowed and "JOURNAL_TAMPERED" in d.reasons and not other.journal.path.exists()


# ---------------------------------------------------------------------------------------------------------- P2-1
def test_p2_1_cancel_strips_whitespace_so_the_cancelled_id_still_dedups(tmp_path):
    t = RecordingTransport()
    coord = _coord(tmp_path, transport=t)
    bid = coord.evaluate(bundle(intent_key="ws")).bundle_id
    c = coord.cancel_bundle(f"  {bid}\n", "padded id")
    assert c.bundle_id == bid and c.handed_to_transport
    d = coord.submit_bundle(bundle(intent_key="ws"))
    assert d.verdict == "DUPLICATE_LOOKUP_REQUIRED" and [x["kind"] for x in t.calls] == ["CANCEL"]


# ---------------------------------------------------------------------------------------------------------- P2-2
def test_p2_2_defi_halt_landing_after_write_ahead_aborts_the_opening(tmp_path):
    t = RecordingTransport()
    rail = DefiYieldClmmRail(tmp_path / "j.json", transport=t, env=DEFI_ARMED, halt_path=tmp_path / "GLOBAL_HALT",
                             max_action_notional_usd="10000", notify=lambda _m: None,
                             clock_ms=_halt_on_journal_write(tmp_path / "GLOBAL_HALT"))
    d = rail.execute(lending())
    assert d.verdict == "ABORTED_HALT" and not d.allowed and not d.handed_to_transport and t.calls == []
    assert [e["kind"] for e in rail.journal.entries] == ["INTENT", "RESULT"]
    assert rail.journal.entries[-1]["payload"]["status"] == "ABORTED_HALT"
    r = rail.execute(_repay(intent_key="after-halt"))               # reductions are never aborted by the halt
    assert r.handed_to_transport and len(t.calls) == 1


# ---------------------------------------------------------------------------------------------------------- P2-3
def test_p2_3_duplicate_keys_and_non_finite_constants_are_refused(tmp_path):
    rail = _rail(tmp_path)
    rail.execute(lending())
    path = rail.journal.path
    raw = path.read_text(encoding="utf-8")
    dup = raw.replace('"kind": "INTENT"', '"kind": "RESULT", "kind": "INTENT"', 1)
    assert dup != raw
    assert dx.verify_chain(json.loads(dup)["entries"])[0]               # last-wins json hides the edit from the hash
    path.write_text(dup, encoding="utf-8")
    assert verify_journal_file(path) == (False, None, "NOT_STRICT_JSON")
    fresh = _rail(tmp_path)
    assert fresh.journal.state == "TAMPERED" and fresh.journal.detail == "NOT_STRICT_JSON"
    assert not fresh.execute(pendle()).allowed
    for const in ("NaN", "Infinity", "-Infinity"):
        path.write_text(raw.replace('{"journal"', '{"x": ' + const + ', "journal"', 1), encoding="utf-8")
        assert verify_journal_file(path) == (False, None, "NOT_STRICT_JSON"), const
