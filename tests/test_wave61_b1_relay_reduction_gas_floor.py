"""Wave 61 B1 (Lane B): the reserve gas floor gates openings only (I10 in apex/live/onchain_relay_transports.py).

A risk-reducing send (health-factor deleverage, unwind) must never be blocked by the reserve floor or by a failed balance read:
  * below the floor            -> sent, gas_floor.floor_waived_for_reduction == "BELOW_FLOOR"
  * balance unreadable          -> sent, gas_floor.floor_waived_for_reduction == "BALANCE_UNVERIFIED"
  * balance below the bundle's own cost (EVM simulated gasFees, Jito tip, Sui gas budget) -> REDUCTION_UNFUNDABLE (cannot land)
Openings keep the fail-closed GAS_FLOOR_BREACH / GAS_FLOOR_UNVERIFIED refusals exactly. Every call goes to an injected fake poster.
W62 C1: the waiver needs a PROVEN reduction (I9): EVM bundles here call an allowlisted (to, selector); Jito / Sui sends carry a
ReductionProof minted by the transport's one-time minter.
"""
from __future__ import annotations

import weakref

import pytest
from eth_account import Account

from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import (EVM_ARMED, JITO_ARMED, SUI_ARMED, SUI_SIG, SUI_TX, FakeRelay,
                                                                evm, evm_ok_answers, jito, jito_ok_answers, sol_b64, sui,
                                                                sui_answers)
from tests.test_wave52_onchain_relay_and_fleet_launcher import SENDER_KEY
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HostRelay, evm_answers, evm_fanout

FEES = 10 ** 15                       # simulated gasFees in the EVM fixtures (GAS_FEES_WEI)
EVM_FLOOR = 10 ** 17                  # min_gas_balance_wei in the evm() / evm_fanout() fixtures
REDUCE_TARGET = "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"
REDUCE_SELECTOR = "0x573ade81"        # Aave repay(address,uint256,uint256,address)
REDUCTION_TARGETS = {"pools": [REDUCE_TARGET]}   # W62 C1: the relay proves the repay from its bytes against these pools (I9)
_ME = Account.from_key(SENDER_KEY).address.lower()


def reduction_tx(nonce=0):
    """A signed tx of ours: repay(asset, 1, 2, onBehalfOf=us) to a reduction-target pool, a PROVEN reduction (I9)."""
    args = b"".join(int(v, 16).to_bytes(32, "big") if isinstance(v, str) else v.to_bytes(32, "big") for v in ("0x" + "c3" * 20, 1, 2, _ME))
    tx = {"type": 2, "chainId": 1, "nonce": nonce, "gas": 200_000, "to": REDUCE_TARGET, "value": 0,
          "data": bytes.fromhex(REDUCE_SELECTOR[2:]) + args, "maxFeePerGas": 30 * 10 ** 9, "maxPriorityFeePerGas": 10 ** 9}
    return "0x" + Account.sign_transaction(tx, SENDER_KEY).raw_transaction.hex().removeprefix("0x")


TX_1559 = reduction_tx(0)
_MINTERS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def proof(t, bundle_id):
    """A ReductionProof for this Jito / Sui transport (its one minter claimed once, as the executor owning the unwind would)."""
    if t not in _MINTERS:
        _MINTERS[t] = t.claim_reduction_minter()
    return _MINTERS[t].mint(bundle_id)


def _balance_failures():
    """Ways a balance read can fail: transport exception, HTTP 5xx, RPC error, malformed amount."""
    return [
        ("network", ConnectionResetError("reset")),
        ("http_503", (503, b"")),
        ("rpc_error", (200, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"header not found"}}')),
        ("malformed", "not-a-number"),
    ]


BALANCE_FAILURES = _balance_failures()


def _evm_ready(answers):
    relay = FakeRelay(answers)
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True, reduction_targets=REDUCTION_TARGETS)
    b = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60)
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"
    return relay, t, b


# ===================================================================================================== EVM single transport
def test_evm_reduction_below_reserve_floor_is_sent_but_opening_is_refused():
    relay, t, b = _evm_ready(evm_ok_answers(balance_wei=EVM_FLOOR // 10))          # covers gasFees, under the reserve floor
    opening = t.send(b.bundle_id)
    assert (opening.status, opening.code) == ("BLOCKED", "GAS_FLOOR_BREACH")
    assert "floor_waived_for_reduction" not in opening.detail["gas_floor"]
    assert "eth_sendBundle" not in relay.methods() and t.bundle_state(b.bundle_id) == "SIMULATED_OK"
    red = t.send(b.bundle_id, risk_reducing=True)
    assert (red.status, red.code) == ("SENT", "RELAY_ACCEPTED")
    assert red.detail["gas_floor"]["floor_waived_for_reduction"] == "BELOW_FLOOR"
    assert red.detail["gas_floor"]["balance_wei"] == str(EVM_FLOOR // 10) and red.detail["gas_floor"]["cost_covered"] is True
    assert relay.methods().count("eth_sendBundle") == 1


@pytest.mark.parametrize("kind,answer", BALANCE_FAILURES, ids=[k for k, _ in BALANCE_FAILURES])
def test_evm_reduction_with_unreadable_balance_is_sent_with_flag(kind, answer):
    answers = evm_ok_answers()
    answers["eth_getBalance"] = answer
    relay, t, b = _evm_ready(answers)
    opening = t.send(b.bundle_id)
    assert (opening.status, opening.code) == ("BLOCKED", "GAS_FLOOR_UNVERIFIED")
    assert "eth_sendBundle" not in relay.methods()
    red = t.send(b.bundle_id, risk_reducing=True)
    assert (red.status, red.code) == ("SENT", "RELAY_ACCEPTED"), kind
    assert red.detail["gas_floor"]["floor_waived_for_reduction"] == "BALANCE_UNVERIFIED"
    assert red.detail["gas_floor"]["code"]                                       # the read failure stays on the audit trail


def test_evm_reduction_with_unknown_simulated_fees_is_sent_with_flag():
    relay, t, b = _evm_ready(evm_ok_answers(balance_wei=0))
    t._get(b.bundle_id).detail["simulation"].pop("gas_fees_wei")                 # cost unknown: cannot judge, cannot refuse
    assert t.send(b.bundle_id).code == "GAS_FLOOR_UNVERIFIED"
    red = t.send(b.bundle_id, risk_reducing=True)
    assert red.status == "SENT" and red.detail["gas_floor"]["code"] == "GAS_FEES_UNKNOWN"
    assert red.detail["gas_floor"]["floor_waived_for_reduction"] == "BALANCE_UNVERIFIED"


def test_evm_reduction_below_its_own_gas_cost_is_refused_distinctly():
    relay, t, b = _evm_ready(evm_ok_answers(balance_wei=FEES - 1))
    red = t.send(b.bundle_id, risk_reducing=True)
    assert (red.status, red.code) == ("BLOCKED", "REDUCTION_UNFUNDABLE")
    assert red.detail["gas_floor"]["cost_covered"] is False
    assert "eth_sendBundle" not in relay.methods() and t.bundle_state(b.bundle_id) == "SIMULATED_OK"
    assert t.send(b.bundle_id).code == "GAS_FLOOR_BREACH"                       # openings unchanged
    # exactly the cost is fundable: the reduction goes out, the reserve floor waived
    relay2, t2, b2 = _evm_ready(evm_ok_answers(balance_wei=FEES))
    red2 = t2.send(b2.bundle_id, risk_reducing=True)
    assert red2.status == "SENT" and red2.detail["gas_floor"]["floor_waived_for_reduction"] == "BELOW_FLOOR"


# ===================================================================================================== Solana Jito
def _jito_ready(answers):
    relay = FakeRelay(answers)
    t = jito(env=JITO_ARMED, poster=relay, allow_network=True)
    b = t.build_bundle([sol_b64(1)], tip_lamports=10_000)
    assert t.simulate(b.bundle_id).status == "SIMULATED_OK"
    return relay, t, b


def test_jito_reduction_below_floor_or_unreadable_is_sent_opening_refused():
    relay, t, b = _jito_ready(jito_ok_answers(balance=1_000_000))                # tip covered, under the 5_000_000 floor
    assert t.send(b.bundle_id).code == "GAS_FLOOR_BREACH" and "sendBundle" not in relay.methods()
    red = t.send(b.bundle_id, risk_reducing=True, reduction_proof=proof(t, b.bundle_id))
    assert (red.status, red.code) == ("SENT", "BLOCK_ENGINE_ACCEPTED")
    assert red.detail["gas_floor"]["floor_waived_for_reduction"] == "BELOW_FLOOR"

    answers = jito_ok_answers()
    answers["getBalance"] = ConnectionResetError("reset")
    relay2, t2, b2 = _jito_ready(answers)
    assert t2.send(b2.bundle_id).code == "GAS_FLOOR_UNVERIFIED"
    red2 = t2.send(b2.bundle_id, risk_reducing=True, reduction_proof=proof(t2, b2.bundle_id))
    assert red2.status == "SENT" and red2.detail["gas_floor"]["floor_waived_for_reduction"] == "BALANCE_UNVERIFIED"


def test_jito_reduction_below_its_own_tip_is_refused():
    relay, t, b = _jito_ready(jito_ok_answers(balance=9_999))
    red = t.send(b.bundle_id, risk_reducing=True, reduction_proof=proof(t, b.bundle_id))
    assert (red.status, red.code) == ("BLOCKED", "REDUCTION_UNFUNDABLE") and "sendBundle" not in relay.methods()
    assert t.send(b.bundle_id).code == "GAS_FLOOR_BREACH"


# ===================================================================================================== Sui
def _sui_ready(answers):
    relay = FakeRelay(answers)
    t = sui(env=SUI_ARMED, poster=relay, allow_network=True)
    p = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000)
    assert t.simulate(p.bundle_id).status == "SIMULATED_OK"
    return relay, t, p


def test_sui_reduction_below_floor_or_unreadable_is_sent_opening_refused():
    answers = sui_answers()
    answers["suix_getBalance"] = {"totalBalance": "50000000"}                  # budget covered, under the 100_000_000 floor
    relay, t, p = _sui_ready(answers)
    assert t.send(p.bundle_id).code == "GAS_FLOOR_BREACH" and "sui_executeTransactionBlock" not in relay.methods()
    red = t.send(p.bundle_id, risk_reducing=True, reduction_proof=proof(t, p.bundle_id))
    assert (red.status, red.code) == ("SENT", "EXECUTED_SUCCESS")
    assert red.detail["gas_floor"]["floor_waived_for_reduction"] == "BELOW_FLOOR"

    answers2 = sui_answers()
    answers2["suix_getBalance"] = {"totalBalance": "NaN"}
    relay2, t2, p2 = _sui_ready(answers2)
    assert t2.send(p2.bundle_id).code == "GAS_FLOOR_UNVERIFIED"
    red2 = t2.send(p2.bundle_id, risk_reducing=True, reduction_proof=proof(t2, p2.bundle_id))
    assert red2.status == "SENT" and red2.detail["gas_floor"]["floor_waived_for_reduction"] == "BALANCE_UNVERIFIED"


def test_sui_reduction_below_its_own_gas_budget_is_refused():
    answers = sui_answers()
    answers["suix_getBalance"] = {"totalBalance": "9999999"}
    relay, t, p = _sui_ready(answers)
    red = t.send(p.bundle_id, risk_reducing=True, reduction_proof=proof(t, p.bundle_id))
    assert (red.status, red.code) == ("BLOCKED", "REDUCTION_UNFUNDABLE")
    assert "sui_executeTransactionBlock" not in relay.methods()
    assert t.send(p.bundle_id).code == "GAS_FLOOR_BREACH"


# ===================================================================================================== MultiBuilderRelayFanout
def _fan_ready(tmp_path, balance_answer):
    answers = evm_answers()
    answers["eth_getBalance"] = balance_answer
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path, reduction_targets=REDUCTION_TARGETS)
    b = fan.build_bundle([TX_1559], target_block=20_000_000, min_timestamp=0, max_timestamp=60)
    assert fan.simulate(b.bundle_id).status == "SIMULATED_OK"
    return relay, fan, b


@pytest.mark.parametrize("balance_answer,opening_code,flag", [
    (hex(EVM_FLOOR // 10), "GAS_FLOOR_BREACH", "BELOW_FLOOR"),
    (ConnectionResetError("reset"), "GAS_FLOOR_UNVERIFIED", "BALANCE_UNVERIFIED"),
    ((503, b""), "GAS_FLOOR_UNVERIFIED", "BALANCE_UNVERIFIED"),
], ids=["below_floor", "network_error", "http_503"])
def test_fanout_reduction_is_not_blocked_by_reserve_floor(tmp_path, balance_answer, opening_code, flag):
    relay, fan, b = _fan_ready(tmp_path, balance_answer)
    opening = fan.send(b.bundle_id)
    assert (opening.status, opening.code) == ("BLOCKED", opening_code)
    assert relay.methods("eth_sendBundle") == [] and fan.fanout_state(b.bundle_id) == "SIMULATED_OK"   # claim released
    red = fan.send(b.bundle_id, risk_reducing=True)
    assert red.status == "SENT" and red.code == "FANOUT_ACCEPTED" and set(red.accepted_builders) == set(BUILDERS)
    for n in BUILDERS:
        assert red.outcome(n).detail["gas_floor"]["floor_waived_for_reduction"] == flag
    assert len(relay.methods("eth_sendBundle")) == len(BUILDERS)


def test_fanout_reduction_below_its_own_gas_cost_is_refused_and_released(tmp_path):
    relay, fan, b = _fan_ready(tmp_path, hex(FEES - 1))
    red = fan.send(b.bundle_id, risk_reducing=True)
    assert (red.status, red.code) == ("BLOCKED", "REDUCTION_UNFUNDABLE")
    assert relay.methods("eth_sendBundle") == [] and fan.fanout_state(b.bundle_id) == "SIMULATED_OK"
    assert fan.send(b.bundle_id).code == "GAS_FLOOR_BREACH"
