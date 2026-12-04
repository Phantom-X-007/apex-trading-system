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
    # F2: a definite verdict on the identical bytes latches the fanout and every leg, so no later pass can send them
    assert fan.fanout_state(b.bundle_id) == T.STATE_SIMULATION_FAILED
    assert {fan.transport(n).bundle_state(b.bundle_id) for n in BUILDERS} == {T.STATE_SIMULATION_FAILED}

    answers2 = evm_answers()
    answers2["eth_callBundle"] = (503, b"busy")
    fan2 = evm_fanout(HostRelay(answers2), tmp_path, simulation_mode="all")
    b2 = evm_build(fan2)
    sim2 = fan2.simulate(b2.bundle_id)
    assert (sim2.status, sim2.code) == (T.SIMULATION_UNAVAILABLE, "HTTP_STATUS")
    assert all(fan2.transport(n).bundle_state(b2.bundle_id) == T.STATE_BUILT for n in BUILDERS)


# ===================================================================================================== W62 A-7 review: fanout + cap
SIM_OK_EVM = evm_answers()["eth_callBundle"]


def _sequence(*answers):
    """An answer that walks through `answers` call by call and repeats the last one."""
    calls = {"n": 0}

    def answer(req):
        calls["n"] += 1
        return answers[min(calls["n"], len(answers)) - 1]
    return answer


@pytest.mark.parametrize("second,status,peer_state,fan_state", [
    (ConnectionResetError("reset"), T.SIMULATION_UNAVAILABLE, T.STATE_BUILT, T.STATE_BUILT),
    ((503, b"busy"), T.SIMULATION_UNAVAILABLE, T.STATE_BUILT, T.STATE_BUILT),
    ({"error": "execution reverted"}, T.STATE_SIMULATION_FAILED, T.STATE_SIMULATION_FAILED, T.STATE_SIMULATION_FAILED),
])
def test_fanout_primary_mode_peers_lose_an_adopted_pass_when_the_primary_resimulate_does_not_pass(tmp_path, second, status,
                                                                                                  peer_state, fan_state):
    """Review P1 (probe596): sim 1 passes and peers adopt it; sim 2 on the primary hits a fault (or a revert). The old head left the
    peers SIMULATED_OK, and send went out to them (SENT FANOUT_ACCEPTED_PARTIAL) although the latest attempt had no pass."""
    answers = evm_answers()
    answers["eth_callBundle"] = _sequence(SIM_OK_EVM, second)
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id).status == T.STATE_SIMULATED_OK
    assert all(fan.transport(n).bundle_state(b.bundle_id) == T.STATE_SIMULATED_OK for n in BUILDERS)
    sim = fan.simulate(b.bundle_id)
    assert sim.status == status
    assert fan.transport(BUILDERS[0]).bundle_state(b.bundle_id) == peer_state
    assert {fan.transport(n).bundle_state(b.bundle_id) for n in BUILDERS[1:]} == {peer_state}
    assert fan.fanout_state(b.bundle_id) == fan_state
    snd = fan.send(b.bundle_id)
    assert snd.status == "BLOCKED" and snd.code in ("SIMULATION_REQUIRED", "STATE_SIMULATION_FAILED")
    assert relay.methods("eth_sendBundle") == [] and relay.methods("eth_getBalance") == []
    assert len(relay.methods("eth_callBundle")) == 2                           # the primary only, twice


def test_fanout_primary_mode_a_retry_after_a_fault_passes_and_sends(tmp_path):
    answers = evm_answers()
    answers["eth_callBundle"] = _sequence(SIM_OK_EVM, ConnectionResetError("reset"), SIM_OK_EVM)
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.simulate(b.bundle_id).status == T.SIMULATION_UNAVAILABLE
    assert fan.simulate(b.bundle_id).status == T.STATE_SIMULATED_OK
    sent = fan.send(b.bundle_id)
    assert (sent.status, sent.code) == (T.STATE_SENT, "FANOUT_ACCEPTED") and len(relay.methods("eth_sendBundle")) == len(BUILDERS)


def test_fanout_primary_mode_blocked_resimulate_also_withdraws_the_pass(tmp_path):
    """A latest attempt that never reached the venue (here: the primary's record is at the I12 cap) is not a pass either."""
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path)
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id, risk_reducing=True).status == T.STATE_SIMULATED_OK
    fan.transport(BUILDERS[0])._records[b.bundle_id].simulation_unavailable = T.MAX_SIMULATION_UNAVAILABLE
    sim = fan.simulate(b.bundle_id, risk_reducing=True)
    assert (sim.status, sim.code) == ("BLOCKED", "SIMULATION_UNAVAILABLE_CAP")
    assert {fan.transport(n).bundle_state(b.bundle_id) for n in BUILDERS[1:]} == {T.STATE_BUILT}
    assert fan.send(b.bundle_id, risk_reducing=True).code == "SIMULATION_REQUIRED"
    assert relay.methods("eth_sendBundle") == []


def test_fanout_all_mode_a_definite_verdict_is_terminal_even_if_the_others_pass_later(tmp_path):
    """Review P2 (probe596): titan says reverted while the others fault; on the re-simulate the others pass. The old head sent the
    bundle titan had definitively said reverts."""
    from tests.test_wave60_b2_multibuilder_and_v3_deploy import HOST
    answers = evm_answers()
    answers[(HOST["titan"], "eth_callBundle")] = {"error": "execution reverted"}
    for n in ("flashbots", "beaverbuild", "buildernet"):
        answers[(HOST[n], "eth_callBundle")] = flaky(TimeoutError("slow"), SIM_OK_EVM)
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path, simulation_mode="all")
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id).status == T.STATE_SIMULATION_FAILED
    assert fan.fanout_state(b.bundle_id) == T.STATE_SIMULATION_FAILED
    again = fan.simulate(b.bundle_id)
    assert (again.status, again.code) == ("BLOCKED", "STATE_SIMULATION_FAILED")
    snd = fan.send(b.bundle_id)
    assert (snd.status, snd.code) == ("BLOCKED", "STATE_SIMULATION_FAILED")
    assert fan.send(b.bundle_id, risk_reducing=True).code == "STATE_SIMULATION_FAILED"
    assert relay.methods("eth_sendBundle") == [] and len(relay.methods("eth_callBundle")) == 4
    for n in BUILDERS:                                                         # a leg reached directly cannot send the bytes either
        assert fan.transport(n).send(b.bundle_id).code == "SIMULATION_REQUIRED"


def test_fanout_all_mode_a_verdict_in_the_same_attempt_as_passes_is_terminal(tmp_path):
    from tests.test_wave60_b2_multibuilder_and_v3_deploy import HOST
    answers = evm_answers()
    answers[(HOST["flashbots"], "eth_callBundle")] = {"error": "execution reverted"}
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path, simulation_mode="all")
    b = evm_build(fan)
    sim = fan.simulate(b.bundle_id)
    assert (sim.status, sim.code) == (T.STATE_SIMULATION_FAILED, "SIMULATION_ERROR")
    assert fan.send(b.bundle_id).status == "BLOCKED" and relay.methods("eth_sendBundle") == []


def test_fanout_all_mode_send_goes_only_to_builders_that_passed_the_latest_attempt(tmp_path):
    from tests.test_wave60_b2_multibuilder_and_v3_deploy import HOST
    answers = evm_answers()
    answers[(HOST["beaverbuild"], "eth_callBundle")] = _sequence(SIM_OK_EVM, (503, b"busy"))
    relay = HostRelay(answers)
    fan = evm_fanout(relay, tmp_path, simulation_mode="all")
    b = evm_build(fan)
    assert set(fan.simulate(b.bundle_id).accepted_builders) == set(BUILDERS)
    sim = fan.simulate(b.bundle_id)
    assert sim.status == T.STATE_SIMULATED_OK and "beaverbuild" not in sim.accepted_builders
    sent = fan.send(b.bundle_id)
    assert sent.status == T.STATE_SENT and HOST["beaverbuild"] not in {h for h, _ in relay.methods("eth_sendBundle")}
    assert len(relay.methods("eth_sendBundle")) == len(BUILDERS) - 1


@pytest.mark.parametrize("kind", ["evm", "jito", "sui"])
@pytest.mark.parametrize("risk_reducing", [False, True])
def test_unavailable_simulations_are_capped_per_record_then_refused_without_network(kind, risk_reducing):
    """Review P3: a persistent fault cannot hammer a relay at tick rate; after the cap the record needs new bytes (a rebuild)."""
    assert T.MAX_SIMULATION_UNAVAILABLE == 8
    t, relay, bid = make(kind, (503, b"busy"), n=10 ** 6)
    for attempt in range(1, T.MAX_SIMULATION_UNAVAILABLE + 1):
        r = t.simulate(bid, risk_reducing=risk_reducing)
        assert r.status == T.SIMULATION_UNAVAILABLE and r.detail["simulation_unavailable_count"] == attempt
    calls = len(relay.calls)
    for _ in range(50):
        r = t.simulate(bid, risk_reducing=risk_reducing)
        assert (r.status, r.code, r.network_called) == ("BLOCKED", "SIMULATION_UNAVAILABLE_CAP", False)
        assert r.detail["action"] == "REBUILD_BUNDLE"
    assert len(relay.calls) == calls and t.bundle_state(bid) == T.STATE_BUILT
    assert t.send(bid, risk_reducing=risk_reducing).code == "SIMULATION_REQUIRED"
    assert relay.methods().count(SIM_METHOD[kind]) == T.MAX_SIMULATION_UNAVAILABLE


def test_the_cap_is_per_record_new_bytes_simulate_again():
    answers = evm_ok_answers()
    healthy = answers["eth_callBundle"]
    answers["eth_callBundle"] = flaky((503, b"busy"), healthy, n=T.MAX_SIMULATION_UNAVAILABLE)
    relay = FakeRelay(answers)
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True)
    bid = t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60).bundle_id
    for _ in range(T.MAX_SIMULATION_UNAVAILABLE):
        t.simulate(bid)
    assert t.simulate(bid).code == "SIMULATION_UNAVAILABLE_CAP"
    assert t.build_bundle([TX_1559], target_block=100, min_timestamp=0, max_timestamp=60).bundle_id == bid   # same bytes, same record
    assert t.simulate(bid).code == "SIMULATION_UNAVAILABLE_CAP"
    bid2 = t.build_bundle([TX_1559], target_block=101, min_timestamp=0, max_timestamp=60).bundle_id
    assert bid2 != bid and t.simulate(bid2).status == T.STATE_SIMULATED_OK
