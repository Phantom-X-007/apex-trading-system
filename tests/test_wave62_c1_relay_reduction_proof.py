"""W62 C1 (Lane B): the relay's reduction waiver needs PROOF, not the caller's word (onchain_relay_transports I9).

Before: `risk_reducing=True` alone skipped arming, the HALT latch, the fanout GLOBAL_HALT and the reserve gas floor. Probe: a disarmed,
halted transport and a no-op transfer sent with risk_reducing=True -> SIMULATED_OK, then SENT RELAY_ACCEPTED.
Now: EVM bundles are proven from the signed bytes (every tx ours, (to, selector) on the owner's reduction_allowlist, default empty);
Jito / Sui bundles need a ReductionProof minted for that bundle_id by the transport's one-time minter. Anything else is an OPENING.
Every network call goes to an injected fake poster; nothing touches a real relay, RPC or key.
"""
from __future__ import annotations

import json

import pytest
from eth_account import Account

from apex.live import mainnet_fleet_wiring as W
from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import (EVM_ARMED, FEE_PAYER, SENDER_KEY, SUI_ARMED, SUI_SIG, SUI_TX, TX_1559,
                                                                FakeRelay, evm, evm_ok_answers, jito, jito_ok_answers, sol_b64, sui,
                                                                sui_answers)
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HostRelay, evm_answers, evm_fanout

TARGET = "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"
REPAY = "0x573ade81"
ALLOW = [(TARGET, REPAY)]
FOREIGN_KEY = "0x" + "77" * 32
OTHER = "0xbBbBBBBbbBBBbbbBbbBbbbbBBbBbbbbBbBbbBBbB"


def evm_rows_answers(balance_wei=10 ** 18):
    """evm_ok_answers with one clean simulation row per bundle tx."""
    answers = evm_ok_answers(balance_wei=balance_wei)
    answers["eth_callBundle"] = lambda req: (200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {
        "results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000} for _ in req["params"][0]["txs"]],
        "totalGasUsed": 21000, "gasFees": "1000000000000000"}}).encode())
    return answers


def signed(nonce=0, *, data=b"", to=TARGET, key=SENDER_KEY, legacy=False):
    tx = {"nonce": nonce, "gas": 200_000, "to": to, "value": 0, "data": data, "chainId": 1}
    tx.update(gasPrice=20 * 10 ** 9) if legacy else tx.update(type=2, maxFeePerGas=30 * 10 ** 9, maxPriorityFeePerGas=10 ** 9)
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x")


def repay(nonce=0, **kw):
    return signed(nonce, data=bytes.fromhex(REPAY[2:]) + bytes(96), **kw)


def build(t, txs, block=100):
    return t.build_bundle(txs, target_block=block, min_timestamp=0, max_timestamp=60).bundle_id


# ===================================================================================================== the audit probe
def test_probe_disarmed_halted_noop_transfer_claimed_as_reduction_is_refused():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env={}, poster=relay, allow_network=True)                      # disarmed, default (empty) reduction allowlist
    t.halt("drill")
    bid = build(t, [TX_1559])                                              # a no-op transfer: no calldata
    sim = t.simulate(bid, risk_reducing=True)
    assert (sim.status, sim.code) == ("BLOCKED", "HALTED") and sim.detail["reduction_unproven"] is True
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "BLOCKED" and sent.detail["reduction_unproven"] is True
    assert relay.calls == [] and t.bundle_state(bid) == "BUILT"


def test_disarmed_unproven_reduction_is_an_opening_not_a_network_call():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_allowlist=ALLOW)
    bid = build(t, [TX_1559])                                              # not on the allowlist
    assert t.simulate(bid, risk_reducing=True).code == "NOT_ARMED" and relay.calls == []


# ===================================================================================================== EVM: proof from the bytes
def test_evm_allowlisted_reduction_is_proven_and_waives_arming_and_halt():
    relay = FakeRelay(evm_rows_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_allowlist=ALLOW)
    t.halt("drill")
    bid = build(t, [repay(0), repay(1, legacy=True)])
    assert t.proves_reduction(bid) is True
    sim = t.simulate(bid, risk_reducing=True)
    assert sim.status == "SIMULATED_OK" and "reduction_unproven" not in sim.detail
    assert t.send(bid, risk_reducing=True).status == "SENT"
    assert t.simulate(bid).code == "HALTED"                                # the same bundle as an opening is still refused
    with pytest.raises(T.TransportBlocked):
        t.claim_reduction_minter()                                         # EVM has no token route


@pytest.mark.parametrize("why,txs,allow", [
    ("default_empty_allowlist", lambda: [repay(0)], None),
    ("selector_not_listed", lambda: [signed(0, data=bytes.fromhex("617ba037") + bytes(96))], ALLOW),
    ("to_not_listed", lambda: [repay(0, to=OTHER)], ALLOW),
    ("one_leg_not_listed", lambda: [repay(0), TX_1559], ALLOW),
    ("short_calldata", lambda: [signed(0, data=bytes.fromhex("573ade"))], ALLOW),
    ("foreign_leg_in_front", lambda: [repay(0, key=FOREIGN_KEY), repay(1)], ALLOW),   # a backrun is not a reduction
])
def test_evm_reduction_unproven_cases_go_through_the_opening_path(why, txs, allow):
    relay = FakeRelay(evm_rows_answers(balance_wei=10 ** 16))             # under the 10**17 reserve floor
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True, reduction_allowlist=allow)
    bid = build(t, txs())
    assert t.proves_reduction(bid) is False, why
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"   # armed: simulates as any opening would
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", "GAS_FLOOR_BREACH")    # the reserve floor applies as for openings (I10)
    assert sent.detail["reduction_unproven"] is True and "eth_sendBundle" not in relay.methods()


def test_evm_tx_call_decodes_to_and_selector_and_refuses_what_it_cannot_prove():
    assert T.evm_tx_call(repay(0)) == (TARGET.lower(), REPAY)
    assert T.evm_tx_call(repay(1, legacy=True)) == (TARGET.lower(), REPAY)
    assert T.evm_tx_call(TX_1559) is None                                  # no calldata
    assert T.evm_tx_call("0x04" + "c0" * 80) is None                       # 7702 never proves a reduction
    assert T.evm_tx_call("0x02" + "ab" * 100) is None


@pytest.mark.parametrize("bad", ["0xab", [("0x12", REPAY)], [(TARGET, "0x573ade")], [(TARGET,)], [(TARGET, REPAY)] * 65])
def test_reduction_allowlist_is_validated(bad):
    with pytest.raises(T.TransportBlocked) as e:
        evm(reduction_allowlist=bad)
    assert e.value.code == "REDUCTION_ALLOWLIST_INVALID"


# ===================================================================================================== Jito / Sui: proof tokens
def _jito(env):
    relay = FakeRelay(jito_ok_answers())
    t = jito(env=env, poster=relay, allow_network=True)
    return t, relay, t.build_bundle([sol_b64(1)], tip_lamports=10_000).bundle_id


def _sui(env):
    relay = FakeRelay(sui_answers())
    t = sui(env=env, poster=relay, allow_network=True)
    return t, relay, t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000).bundle_id


@pytest.mark.parametrize("make", [_jito, _sui], ids=["jito", "sui"])
def test_token_route_proves_one_bundle_on_one_transport(make):
    t, relay, bid = make({})                                               # disarmed
    t.halt("drill")
    bare = t.simulate(bid, risk_reducing=True)
    assert (bare.status, bare.code) == ("BLOCKED", "HALTED") and bare.detail["reduction_unproven"] is True and relay.calls == []
    minter = t.claim_reduction_minter()
    with pytest.raises(T.TransportBlocked) as e:
        t.claim_reduction_minter()                                         # handed out once
    assert e.value.code == "REDUCTION_MINTER_ALREADY_CLAIMED"
    other_t, _r, _b = make({})
    other_proof = other_t.claim_reduction_minter().mint(bid)               # same bundle id, another transport's key
    forged = T.ReductionProof(bid, {"x": b"\x00" * 32})
    for wrong in (other_proof, forged, minter.mint("evm_bundle:" + "0" * 64), "yes", True, None):
        assert t.proves_reduction(bid, wrong) is False
        assert t.simulate(bid, risk_reducing=True, reduction_proof=wrong).code == "HALTED"
    proof = minter.mint(bid)
    assert "tag" not in repr(proof).lower() and proof.bundle_id == bid
    assert t.simulate(bid, reduction_proof=proof).code == "HALTED"        # a proof alone claims nothing
    assert t.simulate(bid, risk_reducing=True, reduction_proof=proof).status == "SIMULATED_OK"
    assert t.send(bid, risk_reducing=True, reduction_proof=proof).status == "SENT"


def test_unproven_token_route_reduction_pays_the_reserve_floor_as_an_opening():
    answers = sui_answers()
    answers["suix_getBalance"] = {"totalBalance": "50000000"}            # under the 100_000_000 floor, covers the budget
    t = sui(env=SUI_ARMED, poster=FakeRelay(answers), allow_network=True)
    bid = t.build_transaction(SUI_TX, [SUI_SIG], gas_budget_mist=10_000_000).bundle_id
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    assert t.send(bid, risk_reducing=True).code == "GAS_FLOOR_BREACH"
    proof = t.claim_reduction_minter().mint(bid)
    red = t.send(bid, risk_reducing=True, reduction_proof=proof)
    assert red.status == "SENT" and red.detail["gas_floor"]["floor_waived_for_reduction"] == "BELOW_FLOOR"


# ===================================================================================================== fanout
def test_fanout_global_halt_holds_unless_every_leg_proves_the_reduction(tmp_path):
    relay = HostRelay(evm_answers())
    fan = evm_fanout(relay, tmp_path, reduction_allowlist=ALLOW)
    noop = fan.build_bundle([TX_1559], target_block=20_000_000, min_timestamp=0, max_timestamp=60).bundle_id
    proven = fan.build_bundle([repay(0)], target_block=20_000_001, min_timestamp=0, max_timestamp=60).bundle_id
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    assert fan.simulate(noop, risk_reducing=True).code == "GLOBAL_HALT" and relay.calls == []
    assert fan.simulate(proven, risk_reducing=True).status == "SIMULATED_OK"
    res = fan.send(proven, risk_reducing=True)
    assert res.status == "SENT" and set(res.accepted_builders) == set(BUILDERS)
    with pytest.raises(T.TransportBlocked) as e:
        evm_fanout(relay, tmp_path, reduction_allowlist=ALLOW).claim_reduction_minter()
    assert e.value.code == "REDUCTION_PROOF_FROM_BYTES"


def test_fanout_refuses_builders_with_different_reduction_allowlists(tmp_path):
    a = evm(env=EVM_ARMED, reduction_allowlist=ALLOW)
    b = evm(env=EVM_ARMED, relay_url="https://rpc.titanbuilder.xyz", relay_allowed_hosts=["rpc.titanbuilder.xyz"])
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("flashbots", a), ("titan", b)], global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    assert e.value.code == "FANOUT_MIXED_REDUCTION_ALLOWLIST"


def test_jito_fanout_token_covers_every_leg_and_a_foreign_fanout_token_does_not(tmp_path):
    def make():
        return T.MultiBuilderRelayFanout.for_jito_regions(
            simulation_rpc_url="https://jito-rpc.solana-provider.example/", simulation_allowed_hosts=["jito-rpc.solana-provider.example"],
            fee_payer=FEE_PAYER, max_tip_lamports=100_000,
            min_balance_lamports=5_000_000, env={}, allow_network=True, poster=HostRelay(jito_ok_answers()),
            global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    fan, other = make(), make()
    bid = fan.build_bundle([sol_b64(1)], tip_lamports=10_000).bundle_id
    other.build_bundle([sol_b64(1)], tip_lamports=10_000)
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    minter = fan.claim_reduction_minter()
    with pytest.raises(T.TransportBlocked):
        fan.claim_reduction_minter()
    foreign = other.claim_reduction_minter().mint(bid)
    assert fan.simulate(bid, risk_reducing=True, reduction_proof=foreign).code == "GLOBAL_HALT"
    proof = minter.mint(bid)
    assert fan.simulate(bid, risk_reducing=True, reduction_proof=proof).status == "SIMULATED_OK"
    assert fan.send(bid, risk_reducing=True, reduction_proof=proof).status == "SENT"


# ===================================================================================================== callers
def _jito_rail(tmp_path, proof_fn):
    relay = FakeRelay(jito_ok_answers())
    t = jito(env={}, poster=relay, allow_network=True)                     # relay disarmed: only a proven unwind goes out
    built = {}

    def builder(o):
        built["bid"] = t.build_bundle([sol_b64(len(built) + 1)], tip_lamports=10_000).bundle_id
        return built["bid"]
    binding = W.RailBinding("DEFI_YIELD_ACTIVE_CLMM_LP", t, builder, payload_notional_usd=lambda bid: 1,
                            reduction_proof=proof_fn(t) if proof_fn else None)
    handler = W.MainnetRailHandler(binding, mode=W.MODE_LIVE_MAINNET_CANARY, policy=W.MicroCanaryPolicy(), env={},
                                   state_dir=tmp_path / "state")
    order = {"rail_id": "DEFI_YIELD_ACTIVE_CLMM_LP", "intent_id": "u1", "client_id": "0x" + "c1" * 16, "strategy_id": "s", "symbol": "LP",
             "side": "SELL", "reduce_only": True, "notional_usd": "0"}
    return handler, order, relay


def test_fleet_wiring_bundle_unwind_needs_the_bindings_reduction_proof(tmp_path):
    handler, order, relay = _jito_rail(tmp_path / "a", None)
    rec = handler.reduce(order)
    assert rec["rail_outcome"] == W.OUTCOME_REJECTED and rec["detail"] == ["SIMULATION:DRY_RUN:NOT_ARMED"] and relay.calls == []

    def proof_fn(t):
        minter = t.claim_reduction_minter()                                # the owner's unwind code holds the minter
        return minter.mint
    handler2, order2, relay2 = _jito_rail(tmp_path / "b", proof_fn)
    rec2 = handler2.reduce(order2)
    assert rec2["rail_outcome"] == W.OUTCOME_ACCEPTED and relay2.methods() == ["simulateBundle", "getBalance", "sendBundle"]

    handler3, order3, relay3 = _jito_rail(tmp_path / "c", lambda t: (lambda bid: (_ for _ in ()).throw(RuntimeError("x"))))
    assert handler3.reduce(order3)["rail_outcome"] == W.OUTCOME_REJECTED and relay3.calls == []   # a failing prover: unproven


def test_stage7_deleverage_without_an_owner_allowlist_is_not_broadcast_disarmed(tmp_path):
    from tests import test_wave60_b5_stage5_7_live_executors as S
    original = S.make_relay
    try:
        S.make_relay = lambda poster, armed=True, allow_network=True: original(poster, armed, allow_network, reduction_allowlist=None)
        ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, armed=False, rail_armed=False, relay_armed=False, halt=True)
    finally:
        S.make_relay = original
    r = ex.check_and_deleverage(S.X.HealthTelemetry("aave_v3", S.POOL, S.D("1.21"), S.NOW - 2_000), S.deleverage_plan())
    assert r.status == "RELAY_SIMULATION_FAILED" and r.transport_result["broadcast"] is False and poster.calls == []
    assert r.transport_result["code"] == "HALTED"                         # the watchdog's own halt latch, now binding
