"""W62 C1 (Lane B): the relay's reduction waiver needs PROOF, not the caller's word (onchain_relay_transports I9).

Before: `risk_reducing=True` alone skipped arming, the HALT latch, the fanout GLOBAL_HALT and the reserve gas floor. Probe: a disarmed,
halted transport and a no-op transfer sent with risk_reducing=True -> SIMULATED_OK, then SENT RELAY_ACCEPTED.
Now: EVM bundles are proven from the signed bytes by built-in reduction RULES with argument checks over the transport's
reduction_targets (repay / withdraw to ourselves, LP decrease / collect to ourselves, a finite approve of a pool that a later call
uses); the owner's (to, selector) reduction_allowlist is only an extra for selectors without a rule. Jito / Sui bundles need a
ReductionProof minted for that bundle_id by the transport's one-time minter. Anything else is an OPENING.
Review fix (W62 C1 P0/P1): with the old selector-only allowlist (default EMPTY) the Stage 7 HF watchdog's own halt blocked its
deleverage even ARMED; and an allowlisted approve(stranger) + withdraw(to=stranger) went out disarmed and halted. Every network call
goes to an injected fake poster; nothing touches a real relay, RPC or key.
"""
from __future__ import annotations

import json

import pytest
from eth_account import Account
from eth_utils import to_checksum_address

from apex.live import mainnet_fleet_wiring as W
from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import (EVM_ARMED, FEE_PAYER, SENDER_KEY, SUI_ARMED, SUI_SIG, SUI_TX, TX_1559,
                                                                FakeRelay, evm, evm_ok_answers, jito, jito_ok_answers, sol_b64, sui,
                                                                sui_answers)
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HostRelay, evm_answers, evm_fanout

ME = Account.from_key(SENDER_KEY).address.lower()
TARGET = "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"                  # a lending pool
NPM = "0x" + "b2" * 20                                                 # a Uniswap v3 NonfungiblePositionManager
TOKEN = "0x" + "c3" * 20
STRANGER = "0x" + "ee" * 20
TARGETS = {"pools": [TARGET], "position_managers": [NPM]}
REPAY = "0x573ade81"
EXTRA = "0x2dad97d4"                                                   # repayWithATokens: no built-in rule, owner allowlist extra
ALLOW = [(TARGET, EXTRA)]
FOREIGN_KEY = "0x" + "77" * 32
OTHER = "0xbBbBBBBbbBBBbbbBbbBbbbbBBbBbbbbBbBbbBBbB"


def w(v):
    return (int(v, 16) if isinstance(v, str) else v).to_bytes(32, "big")


def call(sel, *words):
    return bytes.fromhex(sel[2:]) + b"".join(w(x) for x in words)


def evm_rows_answers(balance_wei=10 ** 18):
    """evm_ok_answers with one clean simulation row per bundle tx."""
    answers = evm_ok_answers(balance_wei=balance_wei)
    answers["eth_callBundle"] = lambda req: (200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {
        "results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000} for _ in req["params"][0]["txs"]],
        "totalGasUsed": 21000, "gasFees": "1000000000000000"}}).encode())
    return answers


def signed(nonce=0, *, data=b"", to=TARGET, key=SENDER_KEY, legacy=False, value=0):
    tx = {"nonce": nonce, "gas": 200_000, "to": to_checksum_address(to), "value": value, "data": data, "chainId": 1}
    tx.update(gasPrice=20 * 10 ** 9) if legacy else tx.update(type=2, maxFeePerGas=30 * 10 ** 9, maxPriorityFeePerGas=10 ** 9)
    return "0x" + Account.sign_transaction(tx, key).raw_transaction.hex().removeprefix("0x")


def repay(nonce=0, on_behalf=ME, **kw):
    return signed(nonce, data=call(REPAY, TOKEN, 10 ** 6, 2, on_behalf), **kw)


def withdraw(nonce=0, to_addr=ME, **kw):
    return signed(nonce, data=call("0x69328dec", TOKEN, 10 ** 6, to_addr), **kw)


def approve(nonce=0, spender=TARGET, amount=10 ** 6, **kw):
    return signed(nonce, data=call("0x095ea7b3", spender, amount), to=TOKEN, **kw)


def build(t, txs, block=100):
    return t.build_bundle(txs, target_block=block, min_timestamp=0, max_timestamp=60).bundle_id


# ===================================================================================================== the audit probe
def test_probe_disarmed_halted_noop_transfer_claimed_as_reduction_is_refused():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_targets=TARGETS)
    t.halt("drill")
    bid = build(t, [TX_1559])                                              # a no-op transfer: no calldata
    sim = t.simulate(bid, risk_reducing=True)
    assert (sim.status, sim.code) == ("BLOCKED", "HALTED") and sim.detail["reduction_unproven"] is True
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "BLOCKED" and sent.detail["reduction_unproven"] is True
    assert relay.calls == [] and t.bundle_state(bid) == "BUILT"


def test_disarmed_unproven_reduction_is_an_opening_not_a_network_call():
    relay = FakeRelay(evm_ok_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_targets=TARGETS)
    bid = build(t, [TX_1559])
    assert t.simulate(bid, risk_reducing=True).code == "NOT_ARMED" and relay.calls == []


# ===================================================================================================== EVM: rules over the bytes
@pytest.mark.parametrize("why,txs", [
    ("repay_on_behalf_of_us", lambda: [repay(0), repay(1, legacy=True)]),
    ("approve_then_repay", lambda: [approve(0), repay(1)]),
    ("withdraw_to_us", lambda: [withdraw(0)]),
    ("lp_unwind", lambda: [signed(0, to=NPM, data=call("0x0c49ccbe", 7, 10 ** 9, 0, 0, 2 ** 32)),
                           signed(1, to=NPM, data=call("0xfc6f7865", 7, ME, 2 ** 128 - 1, 2 ** 128 - 1))]),
    ("morpho_repay", lambda: [signed(0, data=call("0x20b76e81", TOKEN, TOKEN, OTHER, OTHER, 86 * 10 ** 16, 10 ** 6, 0, ME, 288, 0))]),
    ("morpho_withdraw_collateral", lambda: [signed(0, data=call("0x8720316d", TOKEN, TOKEN, OTHER, OTHER, 86 * 10 ** 16, 1, ME, ME))]),
])
def test_evm_rule_proven_reduction_waives_arming_and_halt(why, txs):
    relay = FakeRelay(evm_rows_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_targets=TARGETS)
    t.halt("drill")
    bid = build(t, txs())
    assert t.proves_reduction(bid) is True, why
    sim = t.simulate(bid, risk_reducing=True)
    assert sim.status == "SIMULATED_OK" and "reduction_unproven" not in sim.detail
    sent = t.send(bid, risk_reducing=True)
    if "withdraw" not in why:               # repays and the LP exit are health-neutral from the bytes
        assert sent.status == "SENT"
    else:                                   # W65 N-006: may lower the HF; with no own-RPC no-debt reading the halt holds
        assert sent.code == "HALTED" and sent.detail["reduction_health_unproven"] == "HEALTH_READER_NOT_CONFIGURED"


def test_evm_rule_proof_alone_never_opens_and_has_no_token_route():
    relay = FakeRelay(evm_rows_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_targets=TARGETS)
    t.halt("drill")
    bid = build(t, [repay(0)])
    assert t.simulate(bid).code == "HALTED" and relay.calls == []          # the same bundle as an opening is still refused
    with pytest.raises(T.TransportBlocked) as e:
        t.claim_reduction_minter()                                         # EVM has no token route
    assert e.value.code == "REDUCTION_PROOF_FROM_BYTES"


@pytest.mark.parametrize("why,txs,kw", [
    ("default_no_targets", lambda: [repay(0)], {}),
    ("opening_selector", lambda: [signed(0, data=call("0x617ba037", TOKEN, 1, ME, 0))], {}),
    ("pool_not_a_target", lambda: [repay(0, to=OTHER)], {}),
    ("repay_on_behalf_of_stranger", lambda: [repay(0, on_behalf=STRANGER)], {}),
    ("withdraw_to_stranger", lambda: [withdraw(0, to_addr=STRANGER)], {}),
    ("approve_stranger", lambda: [approve(0, spender=STRANGER), repay(1)], {}),
    ("approve_infinite", lambda: [approve(0, amount=2 ** 256 - 1), repay(1)], {}),
    ("approve_2_255", lambda: [approve(0, amount=2 ** 255), repay(1)], {}),
    ("approve_without_a_later_call", lambda: [repay(0), approve(1)], {}),
    ("approve_alone", lambda: [approve(0)], {}),
    ("approve_token_not_listed", lambda: [approve(0), repay(1)], {"tokens": [OTHER]}),
    ("value_not_zero", lambda: [signed(0, data=call(REPAY, TOKEN, 1, 2, ME), value=1)], {}),
    ("trailing_bytes", lambda: [signed(0, data=call(REPAY, TOKEN, 1, 2, ME) + b"\x00")], {}),
    ("short_calldata", lambda: [signed(0, data=bytes.fromhex("573ade"))], {}),
    ("collect_to_stranger", lambda: [signed(0, to=NPM, data=call("0xfc6f7865", 7, STRANGER, 1, 1))], {}),
    ("decrease_on_a_pool", lambda: [signed(0, data=call("0x0c49ccbe", 7, 1, 0, 0, 2 ** 32))], {}),
    ("morpho_repay_with_callback", lambda: [signed(0, data=call("0x20b76e81", TOKEN, TOKEN, OTHER, OTHER, 1, 1, 0, ME, 288, 32)
                                                   + w(1))], {}),
    ("multicall", lambda: [signed(0, to=NPM, data=call("0xac9650d8", 32, 0))], {}),
    ("one_leg_not_proven", lambda: [repay(0), TX_1559], {}),
    ("foreign_leg_in_front", lambda: [repay(0, key=FOREIGN_KEY), repay(1)], {}),   # a backrun is not a reduction
])
def test_evm_reduction_unproven_cases_go_through_the_opening_path(why, txs, kw):
    relay = FakeRelay(evm_rows_answers(balance_wei=10 ** 16))             # under the 10**17 reserve floor
    targets = None if why == "default_no_targets" else {**TARGETS, **kw}
    t = evm(env=EVM_ARMED, poster=relay, allow_network=True, reduction_targets=targets)
    bid = build(t, txs())
    assert t.proves_reduction(bid) is False, why
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"   # armed: simulates as any opening would
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", "GAS_FLOOR_BREACH")    # the reserve floor applies as for openings (I10)
    assert sent.detail["reduction_unproven"] is True and "eth_sendBundle" not in relay.methods()


def test_owner_allowlist_is_an_extra_for_selectors_without_a_rule_only():
    relay = FakeRelay(evm_rows_answers())
    t = evm(env={}, poster=relay, allow_network=True, reduction_allowlist=ALLOW)
    t.halt("drill")
    extra = build(t, [signed(0, data=call(EXTRA, TOKEN, 1, 2))])
    assert t.proves_reduction(extra) is True
    assert t.simulate(extra, risk_reducing=True).status == "SIMULATED_OK"
    assert t.proves_reduction(build(t, [signed(1, data=call(EXTRA, TOKEN, 1, 2), value=1)], block=101)) is False   # value 0 still
    assert t.proves_reduction(build(t, [repay(2)], block=102)) is False    # a ruled selector needs reduction_targets


def test_evm_tx_call_decodes_to_and_selector_and_refuses_what_it_cannot_prove():
    assert T.evm_tx_call(repay(0)) == (TARGET.lower(), REPAY)
    assert T.evm_tx_call(repay(1, legacy=True)) == (TARGET.lower(), REPAY)
    assert T.evm_tx_fields(repay(0))[1:] == (0, call(REPAY, TOKEN, 10 ** 6, 2, ME))
    assert T.evm_tx_call(TX_1559) is None                                  # no calldata
    assert T.evm_tx_fields("0x04" + "c0" * 80) is None                     # 7702 never proves a reduction
    assert T.evm_tx_call("0x02" + "ab" * 100) is None


@pytest.mark.parametrize("bad", ["0xab", [("0x12", EXTRA)], [(TARGET, "0x573ade")], [(TARGET,)], [(TARGET, EXTRA)] * 65,
                                 [(TARGET, REPAY)], [(TOKEN, "0x095ea7b3")], [(TARGET, "0x69328dec")], [(NPM, "0xac9650d8")],
                                 [(NPM, "0x252dba42")]])
def test_reduction_allowlist_is_validated(bad):
    """A selector with a built-in rule (its argument checks) or a wrapper is never an allowlist entry (review P1, probe S5)."""
    with pytest.raises(T.TransportBlocked) as e:
        evm(reduction_allowlist=bad)
    assert e.value.code == "REDUCTION_ALLOWLIST_INVALID"


@pytest.mark.parametrize("bad", ["0xab", {"pools": TARGET}, {"pools": ["0x12"]}, {"pools": ["0x" + "00" * 20]}, {"routers": [TARGET]},
                                 {"pools": [TARGET] * 65}])
def test_reduction_targets_are_validated(bad):
    with pytest.raises(T.TransportBlocked) as e:
        evm(reduction_targets=bad)
    assert e.value.code == "REDUCTION_TARGETS_INVALID"


def test_reduction_problem_self_check_names_the_gap():
    t = evm(reduction_targets={"pools": [TARGET]})
    repay_call = (TARGET, 0, "0x" + call(REPAY, TOKEN, 1, 2, ME).hex())
    assert t.reduction_problem([repay_call]) is None and t.can_prove_reduction([repay_call]) is True
    assert t.reduction_problem([(OTHER, 0, repay_call[2])]).startswith("NOT_A_PROVEN_REDUCTION:0:")
    assert t.reduction_problem([(TARGET, 1, repay_call[2])]) == "VALUE_NOT_ZERO:0"
    assert t.reduction_problem([("nope", 0, "0x")]) == "CALL_MALFORMED" and t.reduction_problem([]) == "NO_CALLS"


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
    fan = evm_fanout(relay, tmp_path, reduction_targets=TARGETS)
    noop = fan.build_bundle([TX_1559], target_block=20_000_000, min_timestamp=0, max_timestamp=60).bundle_id
    proven = fan.build_bundle([repay(0)], target_block=20_000_001, min_timestamp=0, max_timestamp=60).bundle_id
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    assert fan.simulate(noop, risk_reducing=True).code == "GLOBAL_HALT" and relay.calls == []
    assert fan.simulate(proven, risk_reducing=True).status == "SIMULATED_OK"
    res = fan.send(proven, risk_reducing=True)
    assert res.status == "SENT" and set(res.accepted_builders) == set(BUILDERS)
    assert fan.can_prove_reduction([(TARGET, 0, "0x" + call(REPAY, TOKEN, 1, 2, ME).hex())]) is True
    with pytest.raises(T.TransportBlocked) as e:
        evm_fanout(relay, tmp_path, reduction_targets=TARGETS).claim_reduction_minter()
    assert e.value.code == "REDUCTION_PROOF_FROM_BYTES"


@pytest.mark.parametrize("kw", [{"reduction_allowlist": ALLOW}, {"reduction_targets": TARGETS}])
def test_fanout_refuses_builders_with_different_reduction_rules(tmp_path, kw):
    a = evm(env=EVM_ARMED, **kw)
    b = evm(env=EVM_ARMED, relay_url="https://rpc.titanbuilder.xyz", relay_allowed_hosts=["rpc.titanbuilder.xyz"])
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("flashbots", a), ("titan", b)], global_halt_path=str(tmp_path / "GLOBAL_HALT"))
    assert e.value.code == "FANOUT_MIXED_REDUCTION_RULES"


def _jito_fanout(tmp_path):
    return T.MultiBuilderRelayFanout.for_jito_regions(
        simulation_rpc_url="https://jito-rpc.solana-provider.example/", simulation_allowed_hosts=["jito-rpc.solana-provider.example"],
        fee_payer=FEE_PAYER, max_tip_lamports=100_000,
        min_balance_lamports=5_000_000, env={}, allow_network=True, poster=HostRelay(jito_ok_answers()),
        global_halt_path=str(tmp_path / "GLOBAL_HALT"))


def test_jito_fanout_token_covers_every_leg_and_a_foreign_fanout_token_does_not(tmp_path):
    fan, other = _jito_fanout(tmp_path), _jito_fanout(tmp_path)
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


def test_fanout_minter_claim_is_all_legs_or_none(tmp_path):
    fan = _jito_fanout(tmp_path)
    legs = [fan.transport(n) for n in fan.builder_names]
    legs[-1].claim_reduction_minter()                                      # one leg already handed out elsewhere
    with pytest.raises(T.TransportBlocked) as e:
        fan.claim_reduction_minter()
    assert e.value.code == "REDUCTION_MINTER_ALREADY_CLAIMED"
    for t in legs[:-1]:                                                    # none of the other legs was consumed
        t.claim_reduction_minter()


# ===================================================================================================== callers: fleet unwinds
CLIENT = "0x" + "c1" * 16


def _bundle_rail(tmp_path, *, venue="jito", unwind=True, relay_env=None):
    relay = FakeRelay(jito_ok_answers() if venue == "jito" else evm_rows_answers())
    env = {} if relay_env is None else relay_env
    t = (jito(env=env, poster=relay, allow_network=True) if venue == "jito"
         else evm(env=env, poster=relay, allow_network=True, reduction_targets=TARGETS))
    seq = {"n": 0}

    def builder(o):
        seq["n"] += 1
        if venue == "jito":
            return t.build_bundle([sol_b64(seq["n"])], tip_lamports=10_000).bundle_id
        return build(t, [repay(seq["n"])], block=100 + seq["n"])

    def unwinds(reason):
        return [{"intent_id": "flat-1", "symbol": "LP", "side": "SELL", "reduce_only": True, "notional_usd": "1"}]
    binding = W.RailBinding("DEFI_YIELD_ACTIVE_CLMM_LP", t, builder, payload_notional_usd=lambda bid: 1,
                            unwind_orders=unwinds if unwind else None)
    handler = W.MainnetRailHandler(binding, mode=W.MODE_LIVE_MAINNET_CANARY, policy=W.MicroCanaryPolicy(), env={},
                                   state_dir=tmp_path / "state")
    order = {"rail_id": "DEFI_YIELD_ACTIVE_CLMM_LP", "intent_id": "u1", "client_id": CLIENT, "strategy_id": "s", "symbol": "LP",
             "side": "SELL", "reduce_only": True, "notional_usd": "0"}
    return handler, order, relay, t


@pytest.mark.parametrize("venue", ["jito", "evm"])
@pytest.mark.parametrize("posture", ["ARMED", "HALTED", "DISARMED"])
def test_fleet_bundle_unwinds_go_out_in_every_posture(tmp_path, venue, posture):
    arm = T.SolanaJitoBundleTransport.ARM_ENV if venue == "jito" else T.EvmPrivateRelayTransport.ARM_ENV
    handler, order, relay, t = _bundle_rail(tmp_path, venue=venue, relay_env={} if posture == "DISARMED" else {arm: "1"})
    if posture == "HALTED":
        handler.halt("drill")
        t.halt("drill")                                                    # even the transport's own latch: a proven unwind goes
    rec = handler.reduce(order)
    assert rec["rail_outcome"] == W.OUTCOME_ACCEPTED, rec
    report = handler.flatten("drill")
    assert [u["rail_outcome"] for u in report["unwind"]] == [W.OUTCOME_ACCEPTED], report
    assert relay.methods().count("sendBundle" if venue == "jito" else "eth_sendBundle") == 2


def test_fleet_jito_minter_is_claimed_by_the_handler_and_minted_only_in_reduce_and_flatten(tmp_path):
    handler, order, relay, t = _bundle_rail(tmp_path)
    with pytest.raises(T.TransportBlocked) as e:
        t.claim_reduction_minter()                                         # the handler holds it: nobody else can mint
    assert e.value.code == "REDUCTION_MINTER_ALREADY_CLAIMED"
    rec = handler.submit(dict(order, intent_id="s1", client_id="0x" + "c3" * 16))   # reduce-only via submit(): no proof minted
    assert rec["rail_outcome"] == W.OUTCOME_REJECTED and rec["detail"] == ["SIMULATION:DRY_RUN:NOT_ARMED"] and relay.calls == []
    assert handler.reduce(order)["rail_outcome"] == W.OUTCOME_ACCEPTED
    assert relay.methods() == ["simulateBundle", "getBalance", "sendBundle"]


def test_fleet_jito_rail_without_an_unwind_provider_claims_nothing_and_proves_nothing(tmp_path):
    handler, order, relay, t = _bundle_rail(tmp_path, unwind=False)
    t.claim_reduction_minter()                                             # still unclaimed: the handler took nothing
    rec = handler.reduce(order)
    assert rec["rail_outcome"] == W.OUTCOME_REJECTED and relay.calls == []


def test_fleet_wiring_refuses_a_jito_rail_whose_minter_was_claimed_elsewhere(tmp_path):
    t = jito(env={}, poster=FakeRelay(jito_ok_answers()), allow_network=True)
    t.claim_reduction_minter()
    binding = W.RailBinding("DEFI_YIELD_ACTIVE_CLMM_LP", t, lambda o: "x", payload_notional_usd=lambda bid: 1,
                            unwind_orders=lambda reason: [])
    with pytest.raises(W.MainnetWiringError) as e:
        W.MainnetRailHandler(binding, mode=W.MODE_LIVE_MAINNET_CANARY, policy=W.MicroCanaryPolicy(), env={}, state_dir=tmp_path)
    assert e.value.code == "REDUCTION_MINTER_UNAVAILABLE"


# ===================================================================================================== callers: Stage 7 (probes S1-S5)
def _s():
    from tests import test_wave60_b5_stage5_7_live_executors as S
    return S


def _tele(S, hf="1.21"):
    return S.X.HealthTelemetry("aave_v3", S.POOL, S.D(hf), S.NOW - 2_000)


def _repay_req(S, key="rep-1"):
    return {"action": "REPAY", "protocol": "aave_v3", "contract": S.POOL, "intent_key": key, "amount_usd": "2500"}


POSTURES = {"ARMED": {}, "HALTED": {"halt": True}, "DISARMED": {"armed": False, "rail_armed": False, "relay_armed": False}}
SENT_CALLS = ["eth_callBundle", "eth_getBalance", "eth_sendBundle"]


@pytest.mark.parametrize("posture", sorted(POSTURES))
def test_stage7_hf_watchdog_deleverage_is_sent_after_its_own_halt(tmp_path, posture):
    """Probe S1 (P0): default config (no owner allowlist), ARMED and not halted: the watchdog halts the relay itself, and the old
    selector-only rule then refused the deleverage with zero relay calls. The built-in rules prove it from the bytes."""
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, **POSTURES[posture])
    assert relay.reduction_allowlist == frozenset()
    r = ex.check_and_deleverage(_tele(S), S.deleverage_plan())
    assert ex.halted() and relay.halted                                    # the watchdog's own latch
    assert r.status == T.STATE_SENT and r.transport_result["broadcast"] is True, r
    assert poster.calls == SENT_CALLS


@pytest.mark.parametrize("posture", sorted(POSTURES) + ["OPERATOR_HALT"])
def test_stage7_execute_reduction_is_sent_in_every_posture(tmp_path, posture):
    """Probes S2-S4: execute_reduction ARMED (not halted), relay DISARMED, and halted by the operator."""
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, **POSTURES.get(posture, {}))
    if posture == "OPERATOR_HALT":
        ex.halt("operator")
    r = ex.execute_reduction(_repay_req(S), S.deleverage_plan().txs, S.WINDOW)
    assert r.status == T.STATE_SENT, r
    assert poster.calls == SENT_CALLS


@pytest.mark.parametrize("posture", ["HALTED", "DISARMED"])
def test_stage7_unproven_shapes_and_openings_are_refused_under_the_same_conditions(tmp_path, posture):
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, **POSTURES[posture])
    if posture == "HALTED":
        ex.halt("drill")
    stranger_repay = S.tx(data=S.repay_data(on_behalf=STRANGER), nonce=11)
    supply = S.tx(nonce=12)                                                # supply(...): an opening shape
    for i, txs in enumerate(((S.approve(10 ** 6, nonce=10), stranger_repay), (supply,))):
        r = ex.execute_reduction(_repay_req(S, key=f"rep-{i}"), txs, S.WINDOW)
        # W66 R-209: the executor binds the bytes to REPAY before signing (the relay would refuse them too: HALTED / NOT_ARMED)
        assert r.status == "REFUSED" and r.reasons[0].startswith("TX_NOT_A_REDUCTION:"), r
    assert ex.execute_open(S.supply_req(), [supply], S.WINDOW).status == "REFUSED"
    assert poster.calls == [] and signer.signed == []


def test_stage7_probe_s5_approve_and_withdraw_to_a_stranger_is_refused_disarmed_and_halted(tmp_path):
    """Probe S5 (P1): approve(stranger, 1e30) + withdraw(asset, 1e30, to=stranger) went out under the selector allowlist while
    disarmed and halted. The rules check the arguments, and that allowlist can no longer be configured."""
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, armed=False, rail_armed=False, relay_armed=False, halt=True)
    approve_stranger = S.tx(to=S.TOKEN, data=S.X.SEL_APPROVE + S._word(STRANGER) + S._word(10 ** 30), nonce=10)
    withdraw_stranger = S.tx(data=S.withdraw_data(amount=10 ** 30, to=STRANGER), nonce=11)
    r = ex.check_and_deleverage(_tele(S), S.deleverage_plan(action="WITHDRAW", txs=(approve_stranger, withdraw_stranger)))
    assert r.status == "DELEVERAGE_PLAN_INVALID" and r.reasons[0].startswith("TX_NOT_A_REDUCTION:"), r   # W66 R-209: never signed
    assert poster.calls == [] and signer.signed == []
    with pytest.raises(T.TransportBlocked) as e:
        S.make_relay(S.FakeRelay(), reduction_allowlist=S.REDUCTION_ALLOWLIST)
    assert e.value.code == "REDUCTION_ALLOWLIST_INVALID"


def test_stage7_proven_deleverage_keeps_the_gas_floor_waiver(tmp_path):
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path)
    poster.balance_wei = 10 ** 16                                          # under the 10**17 reserve floor, covers the cost
    r = ex.check_and_deleverage(_tele(S), S.deleverage_plan())
    assert r.status == T.STATE_SENT, r


def test_stage7_every_deleverage_retry_is_proven_again(tmp_path):
    """#568 retries are new bundles: each is proven from its own bytes; a retry whose shape is not a reduction is refused."""
    S = _s()
    ex, rail, relay, poster, signer, sim, clock = S.stage7(tmp_path, armed=False, rail_armed=False, relay_armed=False, halt=True)
    poster.fail["eth_callBundle"] = 1                                      # attempt 1 never reaches a verdict: not broadcast
    r1 = ex.check_and_deleverage(_tele(S), S.deleverage_plan())
    assert r1.transport_result["broadcast"] is False, r1
    later = S.X.BundleWindow(S.WINDOW.target_block + 2, S.WINDOW.min_timestamp, S.WINDOW.max_timestamp)
    bad = (S.approve(2500 * 10 ** 6, nonce=10), S.tx(data=S.repay_data(on_behalf=STRANGER), nonce=11))
    r2 = ex.check_and_deleverage(_tele(S), S.deleverage_plan(txs=bad, window=later))
    assert r2.status == "DELEVERAGE_PLAN_INVALID" and r2.reasons[0].startswith("TX_NOT_A_REDUCTION:"), r2   # W66 R-209
    calls = list(poster.calls)
    latest = S.X.BundleWindow(S.WINDOW.target_block + 4, S.WINDOW.min_timestamp, S.WINDOW.max_timestamp)
    r3 = ex.check_and_deleverage(_tele(S), S.deleverage_plan(window=latest))
    assert r3.status == T.STATE_SENT and poster.calls[len(calls):] == SENT_CALLS, r3


def _boot(tmp_path, S, relay, **rail_kw):
    rail = S.defi.DefiYieldClmmRail(tmp_path / "defi.json", env={}, halt_path=tmp_path / "GLOBAL_HALT",
                                    max_action_notional_usd=S.D("100000"), clock_ms=S.Clock(), **rail_kw)
    return rail, S.X.DefiClmmYieldLiveExecutor(rail, relay, tx_signer=S.Signer(), eth_call_simulator=S.Simulator(), clock_ms=S.Clock())


@pytest.mark.parametrize("why,relay_kw,rail_kw,match", [
    ("no_targets", {"reduction_targets": None}, {}, "no pool / position manager"),
    ("pinned_pool_not_a_target", {}, {"contract_allowlist": {"aave_v3": ["0x" + "a9" * 20]}}, "cannot prove the deleverage"),
    ("pinned_npm_not_a_target", {"reduction_targets": {"pools": ["0x" + "a1" * 20]}},
     {"contract_allowlist": {"hyperswap_v3": ["0x" + "b2" * 20]}}, "cannot prove the deleverage"),
    ("allowlist_only", {"reduction_targets": None, "reduction_allowlist": [("0x" + "a1" * 20, EXTRA)]}, {},
     "no pool / position manager"),
])
def test_stage7_executor_refuses_to_boot_on_a_relay_that_cannot_prove_its_deleverage(tmp_path, why, relay_kw, rail_kw, match):
    S = _s()
    with pytest.raises(S.X.ExecutorConfigError, match=match):
        _boot(tmp_path, S, S.make_relay(S.FakeRelay(), **relay_kw), **rail_kw)


def test_stage7_executor_refuses_a_relay_without_byte_proof_or_with_another_sender(tmp_path):
    S = _s()
    no_proof = type("R", (), {"chain_id": 1, "sender_address": S.SENDER, "build_bundle": print, "simulate": print, "send": print,
                              "cancel": print, "halt": print})()
    with pytest.raises(S.X.ExecutorConfigError, match="cannot prove a reduction"):
        _boot(tmp_path / "a", S, no_proof)
    rail = S.defi.DefiYieldClmmRail(tmp_path / "b.json", env={}, halt_path=tmp_path / "GLOBAL_HALT",
                                    max_action_notional_usd=S.D("100000"), clock_ms=S.Clock())
    with pytest.raises(S.X.ExecutorConfigError, match="signer_address must equal"):
        S.X.DefiClmmYieldLiveExecutor(rail, S.make_relay(S.FakeRelay()), tx_signer=S.Signer(), eth_call_simulator=S.Simulator(),
                                      signer_address="0x" + "99" * 20)
    assert isinstance(rail.transport, S.defi.DisarmedNoopTransport)       # a refused boot never binds the rail
    _rail, ok = _boot(tmp_path / "c", S, S.make_relay(S.FakeRelay()), contract_allowlist={"aave_v3": [S.POOL], "hyperswap_v3": [S.NPM]})
    assert ok.signer_address == S.SENDER
