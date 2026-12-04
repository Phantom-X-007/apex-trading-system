"""W62 A-7 (Lane B): a simulate that reaches no verdict never latches SIMULATION_FAILED (onchain_relay_transports I12).

The bundle id is the signed bytes, so a latch on one transient fault (connection reset, HTTP 5xx, unreadable reply) stranded that
signed transaction for good: a Sui reduction's dry run that hit one ConnectionResetError answered BLOCKED STATE_SIMULATION_FAILED on
the next (healthy) simulate and SIMULATION_REQUIRED on send. Only a definite dry-run verdict from the venue latches now. Every
network call goes to an injected fake poster; nothing touches a real relay, RPC or key.
"""
from __future__ import annotations

import json

import pytest

from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import (EVM_ARMED, JITO_ARMED, SUI_ARMED, SUI_SIG, SUI_TX, TX_1559,
                                                                FakeRelay, evm, evm_ok_answers, jito, jito_ok_answers, sol_b64, sui,
                                                                sui_answers, sui_dry_run)
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HostRelay, evm_answers, evm_build, evm_fanout

SIM_METHOD = {"evm": "eth_callBundle", "jito": "simulateBundle", "sui": "sui_dryRunTransactionBlock"}
RPC_ERROR = (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "internal error"}}).encode())
FAULTS = {
    "connection_reset": (ConnectionResetError("reset by peer"), "NETWORK_ERROR"),
    "timeout": (TimeoutError("read timed out"), "NETWORK_ERROR"),
    "http_503": ((503, b"busy"), "HTTP_STATUS"),
    "http_429": ((429, b"slow down"), "HTTP_STATUS"),
    "unreadable_reply": ((200, b"<html>gateway</html>"), "MALFORMED_REPLY"),
    "no_result": ((200, b'{"jsonrpc":"2.0","id":1}'), "MALFORMED_REPLY"),
    "rpc_error": (RPC_ERROR, "RPC_ERROR"),
    "malformed_simulation": ((200, b'{"jsonrpc":"2.0","id":1,"result":{"unexpected":true}}'), "MALFORMED_SIMULATION"),
}


def flaky(fault, healthy, n=1):
    """An answer that is `fault` for the first n calls, then `healthy`."""
    calls = {"n": 0}

    def answer(req):
        calls["n"] += 1
        return fault if calls["n"] <= n else healthy
    return answer


def make(kind, fault, n=1, *, armed=True):
    if kind == "evm":
        answers = evm_ok_answers()
        answers["eth_callBundle"] = flaky(fault, answers["eth_callBundle"], n)
        relay = FakeRelay(answers)
        t = evm(env=EVM_ARMED if armed else {}, poster=relay, allow_network=True)
        return t, relay, t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60).bundle_id
    if kind == "jito":
        answers = jito_ok_answers()
        answers["simulateBundle"] = flaky(fault, answers["simulateBundle"], n)
        relay = FakeRelay(answers)
        t = jito(env=JITO_ARMED if armed else {}, poster=relay, allow_network=True)
        return t, relay, t.build_bundle([sol_b64(1)], tip_lamports=10_000).bundle_id
    answers = sui_answers()
    answers["sui_dryRunTransactionBlock"] = flaky(fault, answers["sui_dryRunTransactionBlock"], n)
    relay = FakeRelay(answers)
    t = sui(env=SUI_ARMED if armed else {}, poster=relay, allow_network=True)
    return t, relay, t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000).bundle_id


SEND_OK = {"evm": "RELAY_ACCEPTED", "jito": "BLOCK_ENGINE_ACCEPTED", "sui": "EXECUTED_SUCCESS"}


# ===================================================================================================== the audit probe
def test_sui_reduction_dry_run_connection_reset_is_retryable_not_latched():
    """The W62 audit probe: one ConnectionResetError on a Sui reduction's dry run, then a healthy RPC. Armed, so the test does not
    depend on how the reduction waiver is proven (W62 C1): A-7 is about the latch, not the gates."""
    t, relay, bid = make("sui", ConnectionResetError("reset by peer"))
    r = t.simulate(bid, risk_reducing=True)
    assert (r.status, r.code) == (T.SIMULATION_UNAVAILABLE, "NETWORK_ERROR") and r.network_called is True
    assert r.ok is False and r.detail["simulation_unavailable_count"] == 1 and t.bundle_state(bid) == T.STATE_BUILT
    assert t.send(bid, risk_reducing=True).code == "SIMULATION_REQUIRED"      # still needs a passing dry run (I2)
    ok = t.simulate(bid, risk_reducing=True)
    assert (ok.status, ok.code) == (T.STATE_SIMULATED_OK, "DRY_RUN_OK")
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == (T.STATE_SENT, "EXECUTED_SUCCESS")
    assert relay.methods() == ["sui_dryRunTransactionBlock", "sui_dryRunTransactionBlock", "suix_getBalance",
                               "sui_executeTransactionBlock"]
    assert t.send(bid, risk_reducing=True).code == "DUPLICATE_SEND_REFUSED"   # I3 unchanged


# ===================================================================================================== every transport, every fault
@pytest.mark.parametrize("kind", ["evm", "jito", "sui"])
@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_no_verdict_leaves_the_bundle_built_and_retryable(kind, fault):
    answer, code = FAULTS[fault]
    t, relay, bid = make(kind, answer, n=2)
    for attempt in (1, 2):
        r = t.simulate(bid)
        assert (r.status, r.code) == (T.SIMULATION_UNAVAILABLE, code), (kind, fault, r.detail)
        assert r.detail["simulation_unavailable_count"] == attempt and r.detail["state"] == T.STATE_BUILT
        assert t.bundle_state(bid) == T.STATE_BUILT
        assert t.send(bid).code == "SIMULATION_REQUIRED"
    assert t.simulate(bid).status == T.STATE_SIMULATED_OK
    sent = t.send(bid)
    assert (sent.status, sent.code) == (T.STATE_SENT, SEND_OK[kind])
    assert relay.methods().count(SIM_METHOD[kind]) == 3


@pytest.mark.parametrize("kind,answer,code", [
    ("evm", {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000, "revert": "0x"}], "gasFees": "1"}, "SIMULATION_REVERTED"),
    ("evm", {"error": "execution reverted", "results": []}, "SIMULATION_ERROR"),
    ("jito", {"context": {"slot": 1}, "value": {"summary": {"failed": {"error": "boom"}}, "transactionResults": []}},
     "SIMULATION_FAILED"),
    ("jito", {"context": {"slot": 1}, "value": {"summary": "succeeded", "transactionResults": [{"err": {"Custom": 1}}]}},
     "SIMULATION_TX_ERROR"),
    ("sui", sui_dry_run(status="failure"), "DRY_RUN_FAILED"),
    ("sui", sui_dry_run(budget="9999999"), "GAS_BUDGET_MISMATCH"),
    ("sui", sui_dry_run(owner="0x" + "cd" * 32), "GAS_OWNER_MISMATCH"),
    ("sui", sui_dry_run(sender="0x" + "cd" * 32), "SENDER_MISMATCH"),
    ("sui", sui_dry_run(comp="9000000", storage="1000001"), "GAS_BUDGET_EXCEEDED"),
])
def test_a_definite_verdict_still_latches_simulation_failed(kind, answer, code):
    t, relay, bid = make(kind, answer, n=10 ** 6)
    r = t.simulate(bid, risk_reducing=True)
    assert (r.status, r.code) == (T.STATE_SIMULATION_FAILED, code)
    assert t.bundle_state(bid) == T.STATE_SIMULATION_FAILED
    again = t.simulate(bid, risk_reducing=True)
    assert (again.status, again.code) == ("BLOCKED", "STATE_SIMULATION_FAILED") and again.network_called is False
    assert t.send(bid, risk_reducing=True).code == "SIMULATION_REQUIRED"
    assert relay.methods() == [SIM_METHOD[kind]]
    assert code in type(t).SIMULATION_VERDICT_CODES


def test_sui_reply_without_an_effects_status_is_not_a_verdict():
    t, _relay, bid = make("sui", {"effects": {}, "input": {}})
    r = t.simulate(bid)
    assert (r.status, r.code) == (T.SIMULATION_UNAVAILABLE, "MALFORMED_SIMULATION") and t.bundle_state(bid) == T.STATE_BUILT


def test_a_failed_resimulation_drops_a_pass_back_to_built():
    answers = evm_ok_answers()
    seq = iter([answers["eth_callBundle"], (502, b"bad gateway"), answers["eth_callBundle"]])
    answers["eth_callBundle"] = lambda req: next(seq)
    relay = FakeRelay(answers)
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    bid = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60).bundle_id
    assert t.simulate(bid).status == T.STATE_SIMULATED_OK
    r = t.simulate(bid)
    assert (r.status, r.code) == (T.SIMULATION_UNAVAILABLE, "HTTP_STATUS") and t.bundle_state(bid) == T.STATE_BUILT
    assert t.send(bid).code == "SIMULATION_REQUIRED"                           # the latest attempt did not pass
    assert "eth_sendBundle" not in relay.methods()
    assert t.simulate(bid).status == T.STATE_SIMULATED_OK and t.send(bid).status == T.STATE_SENT


def test_a_cancel_that_races_an_unavailable_simulation_is_kept():
    holder = {}

    def cancel_then_fail(req):
        holder["t"].cancel(holder["bid"], "operator")
        return 503, b"busy"
    answers = sui_answers()
    answers["sui_dryRunTransactionBlock"] = cancel_then_fail
    t = sui(env=SUI_ARMED, poster=FakeRelay(answers), allow_network=True)
    holder["t"], holder["bid"] = t, t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000).bundle_id
    r = t.simulate(holder["bid"])
    assert r.status == T.SIMULATION_UNAVAILABLE and r.detail["state"] == T.STATE_CANCELLED
    assert t.bundle_state(holder["bid"]) == T.STATE_CANCELLED


def test_unavailable_simulation_keeps_every_other_gate():
    t, relay, bid = make("evm", (503, b"busy"), armed=False)
    assert t.simulate(bid).status == "DRY_RUN" and relay.calls == []           # I1: disarmed openings never reach the network
    t.halt("operator")
    assert t.simulate(bid).code == "HALTED" and relay.calls == []


# ===================================================================================================== fanout
def test_fanout_primary_transport_fault_is_retryable_on_every_builder(tmp_path):
    answers = evm_answers()
    answers["eth_callBundle"] = flaky(ConnectionResetError("reset"), answers["eth_callBundle"])
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    sim = fan.simulate(b.bundle_id)
    assert (sim.status, sim.code) == (T.SIMULATION_UNAVAILABLE, "NETWORK_ERROR")
    assert all(fan.transport(n).bundle_state(b.bundle_id) == T.STATE_BUILT for n in BUILDERS)
    assert fan.send(b.bundle_id).code == "SIMULATION_REQUIRED" and relay.methods("eth_sendBundle") == []
    assert fan.simulate(b.bundle_id).status == T.STATE_SIMULATED_OK
    assert fan.send(b.bundle_id).status == T.STATE_SENT


def test_fanout_all_mode_verdict_beats_a_transport_fault_and_faults_alone_stay_retryable(tmp_path):
    from tests.test_wave60_b2_multibuilder_and_v3_deploy import HOST
    answers = evm_answers()
    answers[(HOST["flashbots"], "eth_callBundle")] = (503, b"busy")
    answers[(HOST["titan"], "eth_callBundle")] = {"error": "execution reverted"}
    for n in ("beaverbuild", "buildernet"):
        answers[(HOST[n], "eth_callBundle")] = TimeoutError("slow")
    fan = evm_fanout(HostRelay(answers), tmp_path, simulation_mode="all")
    b = evm_build(fan)
    sim = fan.simulate(b.bundle_id)
    assert (sim.status, sim.code) == (T.STATE_SIMULATION_FAILED, "SIMULATION_ERROR")
    assert fan.transport("titan").bundle_state(b.bundle_id) == T.STATE_SIMULATION_FAILED
    assert {fan.transport(n).bundle_state(b.bundle_id) for n in ("flashbots", "beaverbuild", "buildernet")} == {T.STATE_BUILT}

    answers2 = evm_answers()
    answers2["eth_callBundle"] = (503, b"busy")
    fan2 = evm_fanout(HostRelay(answers2), tmp_path, simulation_mode="all")
    b2 = evm_build(fan2)
    sim2 = fan2.simulate(b2.bundle_id)
    assert (sim2.status, sim2.code) == (T.SIMULATION_UNAVAILABLE, "HTTP_STATUS")
    assert all(fan2.transport(n).bundle_state(b2.bundle_id) == T.STATE_BUILT for n in BUILDERS)
