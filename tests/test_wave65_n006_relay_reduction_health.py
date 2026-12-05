"""W65 N-006 (Lane B): a "proven reduction" only skips HALT / arming when it cannot walk a loan to the liquidation edge.

Audit probe (phantom-review 2026-12-05, drift/GATES.md N1): a full Aave collateral withdraw to the owner, with debt open, matched the
#606 reduction rules, so a halted, disarmed relay sent it (SIMULATED_OK, then SENT). Withdrawing collateral LOWERS the health factor.
Now the halt / arming waiver needs a HEALTH-NEUTRAL bundle (approvals, repays, NPM LP exits) or a no-debt reading from the owner's
own `health_reader` RPC on every position the bundle withdraws from. Review fix (P1-a): the relay's eth_callBundle reply is never
trusted for this (a builder can forge healthFactorBefore/After). Review fix (P1-b): LP exits and no-debt withdraws go out under HALT.
The approve ceiling is 2**128, the signer's own cap. Every network call goes to an injected fake poster.
"""
from __future__ import annotations

import json

import pytest
from eth_hash.auto import keccak

from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import EVM_ARMED, FakeRelay, evm
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HOST, HostRelay, evm_fanout
from tests.test_wave62_c1_relay_reduction_proof import (ALLOW, EXTRA, ME, NPM, OTHER, TARGET, TARGETS, TOKEN, approve, build,
                                                        call, repay, signed)

ALL = 2 ** 256 - 1                                                     # Aave withdraw(type(uint256).max): the full collateral
WAD = 10 ** 18
READER_HOST = "own-node.apex.example"                                  # OUR OWN RPC (never a builder)
READER = f"https://{READER_HOST}/rpc"
MARKET = [TOKEN, TOKEN, OTHER, OTHER, 86 * 10 ** 16]


def word(v):
    return "%064x" % v


def aave_account(debt):
    """getUserAccountData: (totalCollateralBase, totalDebtBase, availableBorrowsBase, liqThreshold, ltv, healthFactor)."""
    return "0x" + word(10 ** 12) + word(debt) + word(0) + word(8500) + word(8000) + word(ALL if debt == 0 else 11 * WAD // 10)


def morpho_position(borrow_shares):
    return "0x" + word(0) + word(borrow_shares) + word(10 ** 24)


def answers(hf=None, balance_wei=10 ** 18, debt=None, borrow_shares=None, eth_call=None):
    """One clean simulation row per tx. `hf` = (before, after) the RELAY's reply claims (never trusted). `debt` / `borrow_shares`:
    what OUR reader reports for Aave / Morpho; `eth_call` overrides the reader answer entirely."""
    def call_bundle(req):
        res = {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000} for _ in req["params"][0]["txs"]],
               "totalGasUsed": 21000, "gasFees": "1000000000000000"}
        if hf is not None:
            res["healthFactorBefore"], res["healthFactorAfter"] = hf
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()

    def read(req):
        data = req["params"][0]["data"]
        if data.startswith(T.SEL_AAVE_GET_USER_ACCOUNT_DATA):
            return aave_account(debt if debt is not None else 0)
        return morpho_position(borrow_shares if borrow_shares is not None else 0)
    return {"eth_callBundle": call_bundle, "eth_getBalance": hex(balance_wei),
            "eth_sendBundle": {"bundleHash": "0x" + "ef" * 32}, "eth_cancelBundle": None,
            "eth_call": read if eth_call is None else eth_call}


def full_withdraw(nonce=0):
    return signed(nonce, data=call("0x69328dec", TOKEN, ALL, ME))


def morpho_withdraw_all(nonce=0):
    return signed(nonce, data=call("0x8720316d", *MARKET, 10 ** 24, ME, ME))


def lp_exit(nonce=0):
    return [signed(nonce, to=NPM, data=call("0x0c49ccbe", 7, 10 ** 9, 0, 0, 2 ** 32)),
            signed(nonce + 1, to=NPM, data=call("0xfc6f7865", 7, ME, 2 ** 128 - 1, 2 ** 128 - 1))]


def relay_for(name, reader=False, **kw):
    poster = FakeRelay(answers(**kw))
    extra = dict(health_reader_url=READER, health_reader_allowed_hosts=[READER_HOST]) if reader else {}
    t = evm(env=EVM_ARMED if name == "HALTED" else {}, poster=poster, allow_network=True, reduction_targets=TARGETS, **extra)
    if name == "HALTED":
        t.halt("hf-watchdog")
    return t, poster


def offline(name):
    return "HALTED" if name == "HALTED" else "NOT_ARMED"


def reads(poster):
    return [(url, req["params"][0]) for url, req, _ in poster.calls if req["method"] == "eth_call"]


WITHDRAWS = [("aave_full_withdraw", lambda: [full_withdraw()]),
             ("morpho_withdraw_collateral", lambda: [morpho_withdraw_all()]),
             ("token_repay_then_full_withdraw", lambda: [repay(0), full_withdraw(1)])]


# ===================================================================================================== the audit probe (fails on #606)
@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs", WITHDRAWS)
def test_probe_n006_collateral_withdrawal_without_a_health_reader_is_refused(name, why, txs):
    t, poster = relay_for(name)
    bid = build(t, txs())
    assert t.proves_reduction(bid) is True, why                           # still a reduction SHAPE (funds come to us)
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"   # a read: no broadcast
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", offline(name)), (why, sent)
    assert sent.detail["reduction_health_unproven"] == "HEALTH_READER_NOT_CONFIGURED"
    assert "eth_sendBundle" not in poster.methods() and t.bundle_state(bid) == "SIMULATED_OK"


# ===================================================================================================== P1-a: the relay's word is not proof
@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("reader", [False, True])
@pytest.mark.parametrize("why,txs", WITHDRAWS[:2])
def test_forged_relay_health_factor_no_longer_unlocks_a_withdraw(name, reader, why, txs):
    forged = (str(11 * WAD // 10), hex(ALL))                              # "HF rises to infinity", says the builder
    t, poster = relay_for(name, reader=reader, hf=forged, debt=5 * 10 ** 8, borrow_shares=10 ** 20)
    bid = build(t, txs())
    sim = t.simulate(bid, risk_reducing=True)
    assert sim.status == "SIMULATED_OK" and "health_factor" not in sim.detail
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", offline(name)), (why, sent)
    assert sent.detail["reduction_health_unproven"] == ("DEBT_OPEN" if reader else "HEALTH_READER_NOT_CONFIGURED")
    assert "eth_sendBundle" not in poster.methods()
    assert all(url == READER for url, _ in reads(poster))                  # the only health read goes to OUR RPC


# ===================================================================================================== P1-b: genuine reductions go out
@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs", [("approve_then_repay", lambda: [approve(0), repay(1)]),
                                     ("repays_only", lambda: [repay(0), repay(1, legacy=True)]),
                                     ("morpho_repay", lambda: [signed(0, data=call("0x20b76e81", *MARKET, 10 ** 6, 0, ME, 288, 0))]),
                                     ("lp_exit", lp_exit),
                                     ("approve_npm_then_lp_exit", lambda: [approve(0, spender=NPM)] + lp_exit(1)),
                                     ("repay_and_lp_exit", lambda: [repay(0)] + lp_exit(1))])
def test_health_neutral_bundle_goes_out_under_halt_and_disarmed_without_a_reader(name, why, txs):
    t, poster = relay_for(name)
    bid = build(t, txs())
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "SENT" and "reduction_health_unproven" not in sent.detail, (why, sent)
    assert reads(poster) == []                                            # neutral from the bytes: no read needed


@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs", WITHDRAWS + [("lp_exit_and_withdraw", lambda: lp_exit(0) + [full_withdraw(2)])])
def test_no_debt_withdraw_read_on_our_own_rpc_goes_out_under_halt_and_disarmed(name, why, txs):
    t, poster = relay_for(name, reader=True)
    bid = build(t, txs())
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "SENT" and "reduction_health_unproven" not in sent.detail and "reduction_unproven" not in sent.detail
    assert poster.methods()[-1] == "eth_sendBundle"
    got = reads(poster)
    assert got and all(url == READER for url, _ in got)
    me = word(int(ME, 16))
    for _, params in got:
        if params["data"].startswith(T.SEL_AAVE_GET_USER_ACCOUNT_DATA):
            assert params == {"to": TARGET.lower(), "data": T.SEL_AAVE_GET_USER_ACCOUNT_DATA + me}
        else:                                                             # Morpho Id = keccak256(abi.encode(marketParams))
            market_id = keccak(b"".join(int(v, 16).to_bytes(32, "big") if isinstance(v, str) else v.to_bytes(32, "big")
                                        for v in MARKET)).hex()
            assert params == {"to": TARGET.lower(), "data": T.SEL_MORPHO_POSITION + market_id + me}


@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs,kw", [("aave_debt_open", lambda: [full_withdraw()], {"debt": 1}),
                                        ("morpho_borrow_open", lambda: [morpho_withdraw_all()], {"borrow_shares": 1}),
                                        ("repay_1wei_then_withdraw", lambda: [repay(0), full_withdraw(1)], {"debt": 10 ** 8})])
def test_withdraw_with_debt_open_is_refused_under_halt_and_disarmed(name, why, txs, kw):
    t, poster = relay_for(name, reader=True, **kw)
    bid = build(t, txs())
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", offline(name)) and sent.detail["reduction_health_unproven"] == "DEBT_OPEN"
    assert "eth_sendBundle" not in poster.methods() and t.bundle_state(bid) == "SIMULATED_OK"


@pytest.mark.parametrize("bad", ["0x" + "00" * 32, "0x", None, 7, "0x" + "zz" * 192, RuntimeError("rpc down"),
                                 (500, b"oops"), (200, json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": 3}}).encode())])
def test_unreadable_own_rpc_reply_fails_closed(bad):
    t, poster = relay_for("HALTED", reader=True, eth_call=lambda req: bad)
    bid = build(t, [full_withdraw()])
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.code == "HALTED" and sent.detail["reduction_health_unproven"] == "HEALTH_READ_FAILED"
    assert "eth_sendBundle" not in poster.methods()


def test_allowlist_extra_is_never_health_proven_even_with_a_reader():
    poster = FakeRelay(answers())
    t = evm(env=EVM_ARMED, poster=poster, allow_network=True, reduction_targets=TARGETS, reduction_allowlist=ALLOW,
            health_reader_url=READER, health_reader_allowed_hosts=[READER_HOST])
    t.halt("hf-watchdog")
    bid = build(t, [signed(0, data=call(EXTRA, TOKEN, 10 ** 6, 2))])
    assert t.proves_reduction(bid) is True and t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.code == "HALTED" and sent.detail["reduction_health_unproven"] == "HEALTH_UNPROVABLE_CALL"
    assert reads(poster) == []


def test_unsimulated_withdraw_does_no_health_read():
    t, poster = relay_for("HALTED", reader=True)
    bid = build(t, [full_withdraw()])
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "BLOCKED" and sent.detail["reduction_health_unproven"] == "HEALTH_READ_SKIPPED" and poster.calls == []


@pytest.mark.parametrize("host", ["relay.flashbots.net", HOST["titan"]])
def test_health_reader_on_a_builder_host_is_refused(host):
    with pytest.raises(T.TransportBlocked) as e:
        evm(env={}, poster=FakeRelay(answers()), health_reader_url=f"https://{host}/", health_reader_allowed_hosts=[host])
    assert e.value.code == "HEALTH_READER_IS_RELAY"


def test_health_reader_host_must_be_allowlisted():
    with pytest.raises(T.TransportBlocked) as e:
        evm(env={}, poster=FakeRelay(answers()), health_reader_url=READER)
    assert e.value.code == "RELAY_HOST_NOT_ALLOWLISTED"


def test_armed_withdrawal_without_health_proof_is_an_opening_not_a_waiver():
    poster = FakeRelay(answers(balance_wei=10 ** 16))                     # under the 10**17 reserve floor
    t = evm(env=EVM_ARMED, poster=poster, allow_network=True, reduction_targets=TARGETS)
    bid = build(t, [full_withdraw()])
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert (sent.status, sent.code) == ("BLOCKED", "GAS_FLOOR_BREACH")    # no reduction floor waiver either
    assert sent.detail["reduction_unproven"] is True


# ===================================================================================================== approve ceiling = signer's cap
@pytest.mark.parametrize("amount,proven", [(2 ** 128 - 1, True), (2 ** 128, False), (2 ** 255 - 1, False)])
def test_reduction_approve_ceiling_is_two_to_the_128(amount, proven):
    t = evm(env={}, reduction_targets=TARGETS)
    assert t.proves_reduction(build(t, [approve(0, amount=amount), repay(1)])) is proven


# ===================================================================================================== fanout GLOBAL_HALT
def test_fanout_global_halt_waives_only_health_safe_reductions(tmp_path):
    relay = HostRelay(answers(hf=(str(WAD), hex(ALL))))                   # forged relay HF on every leg
    fan = evm_fanout(relay, tmp_path, reduction_targets=TARGETS)
    out = fan.build_bundle([full_withdraw()], target_block=20_000_000, min_timestamp=0, max_timestamp=60).bundle_id
    rep = fan.build_bundle([approve(0), repay(1)], target_block=20_000_001, min_timestamp=0, max_timestamp=60).bundle_id
    lp = fan.build_bundle(lp_exit(), target_block=20_000_002, min_timestamp=0, max_timestamp=60).bundle_id
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    assert fan.simulate(out, risk_reducing=True).status == "SIMULATED_OK"
    assert fan.send(out, risk_reducing=True).code == "GLOBAL_HALT"
    for bid in (rep, lp):
        assert fan.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
        res = fan.send(bid, risk_reducing=True)
        assert res.status == "SENT" and set(res.accepted_builders) == set(BUILDERS)


@pytest.mark.parametrize("debt,sent", [(0, True), (1, False)])
def test_fanout_global_halt_no_debt_withdraw_reads_our_rpc(tmp_path, debt, sent):
    relay = HostRelay(answers(debt=debt))
    fan = evm_fanout(relay, tmp_path, reduction_targets=TARGETS, health_reader_url=READER,
                     health_reader_allowed_hosts=[READER_HOST])
    bid = fan.build_bundle([full_withdraw()], target_block=20_000_000, min_timestamp=0, max_timestamp=60).bundle_id
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    assert fan.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    res = fan.send(bid, risk_reducing=True)
    assert (res.status == "SENT") is sent and (res.code == "GLOBAL_HALT") is not sent, res
    hosts = {h for h, req, _ in relay.calls if req["method"] == "eth_call"}
    assert hosts == {READER_HOST}


def test_fanout_refuses_mixed_health_readers():
    a = evm(env={}, poster=FakeRelay(answers()), relay_url=T.ETHEREUM_BUILDER_RELAYS["flashbots"],
            health_reader_url=READER, health_reader_allowed_hosts=[READER_HOST])
    b = evm(env={}, poster=FakeRelay(answers()), relay_url=T.ETHEREUM_BUILDER_RELAYS["titan"],
            relay_allowed_hosts=[HOST["titan"]])
    with pytest.raises(T.TransportBlocked) as e:
        T.MultiBuilderRelayFanout([("flashbots", a), ("titan", b)])
    assert e.value.code == "FANOUT_MIXED_HEALTH_READERS"
