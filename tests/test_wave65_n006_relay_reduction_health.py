"""W65 N-006 (Lane B): a "proven reduction" only skips HALT / arming when it cannot walk a loan to the liquidation edge.

Audit probe (phantom-review 2026-12-05, drift/GATES.md N1): a full Aave collateral withdraw to the owner, with debt open, matched the
#606 reduction rules, so a halted, disarmed relay sent it (SIMULATED_OK, then SENT). Withdrawing collateral LOWERS the health factor.
Now the halt / arming waiver needs a repay-only bundle (approvals + repays: debt only falls) or a simulation that reports the health
factor not falling; without a reading the bundle is an opening (refused under HALT / disarmed). The approve ceiling is 2**128, the
signer's own cap. Every network call goes to an injected fake poster.
"""
from __future__ import annotations

import json

import pytest

from apex.live import onchain_relay_transports as T
from tests.test_wave52_onchain_relay_and_fleet_launcher import EVM_ARMED, FakeRelay, evm
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, HostRelay, evm_fanout
from tests.test_wave62_c1_relay_reduction_proof import (ME, NPM, OTHER, TARGETS, TOKEN, approve, build, call, repay, signed)

ALL = 2 ** 256 - 1                                                     # Aave withdraw(type(uint256).max): the full collateral
WAD = 10 ** 18


def answers(hf=None, balance_wei=10 ** 18):
    """One clean simulation row per tx; `hf` = (before, after) health factors (WAD) the simulation reports, or None."""
    def call_bundle(req):
        res = {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000} for _ in req["params"][0]["txs"]],
               "totalGasUsed": 21000, "gasFees": "1000000000000000"}
        if hf is not None:
            res["healthFactorBefore"], res["healthFactorAfter"] = hf
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
    return {"eth_callBundle": call_bundle, "eth_getBalance": hex(balance_wei),
            "eth_sendBundle": {"bundleHash": "0x" + "ef" * 32}, "eth_cancelBundle": None}


def full_withdraw(nonce=0):
    return signed(nonce, data=call("0x69328dec", TOKEN, ALL, ME))


def morpho_withdraw_all(nonce=0):
    return signed(nonce, data=call("0x8720316d", TOKEN, TOKEN, OTHER, OTHER, 86 * 10 ** 16, 10 ** 24, ME, ME))


def lp_exit():
    return [signed(0, to=NPM, data=call("0x0c49ccbe", 7, 10 ** 9, 0, 0, 2 ** 32)),
            signed(1, to=NPM, data=call("0xfc6f7865", 7, ME, 2 ** 128 - 1, 2 ** 128 - 1))]


def posture(t, name):
    if name == "HALTED":
        t.halt("hf-watchdog")


def relay_for(name, hf=None):
    poster = FakeRelay(answers(hf))
    t = evm(env=EVM_ARMED if name == "HALTED" else {}, poster=poster, allow_network=True, reduction_targets=TARGETS)
    posture(t, name)
    return t, poster


# ===================================================================================================== the audit probe (fails on #606)
@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs", [("aave_full_withdraw", lambda: [full_withdraw()]),
                                     ("morpho_withdraw_collateral", lambda: [morpho_withdraw_all()]),
                                     ("token_repay_then_full_withdraw", lambda: [repay(0), full_withdraw(1)]),
                                     ("lp_exit", lp_exit)])
def test_probe_n006_collateral_withdrawal_without_a_health_reading_is_refused(name, why, txs):
    t, poster = relay_for(name)
    bid = build(t, txs())
    assert t.proves_reduction(bid) is True, why                           # still a reduction SHAPE (funds come to us)
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"   # a read: lets the HF be measured under HALT
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "BLOCKED" and sent.code == ("HALTED" if name == "HALTED" else "NOT_ARMED"), (why, sent)
    assert sent.detail["reduction_health_unproven"] == "HEALTH_FACTOR_UNAVAILABLE"
    assert "eth_sendBundle" not in poster.methods() and t.bundle_state(bid) == "SIMULATED_OK"


@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("hf,why", [((str(18 * WAD // 10), str(WAD)), "HEALTH_FACTOR_FALLS"),
                                    ((str(WAD), "garbage"), "HEALTH_FACTOR_UNAVAILABLE"),
                                    ((str(WAD), None), "HEALTH_FACTOR_UNAVAILABLE"),
                                    ((1.5, 2.0), "HEALTH_FACTOR_UNAVAILABLE")])
def test_withdrawal_whose_simulated_health_factor_falls_or_is_unreadable_is_refused(name, hf, why):
    t, poster = relay_for(name, hf=hf)
    bid = build(t, [full_withdraw()])
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "BLOCKED" and sent.detail["reduction_health_unproven"] == why, sent
    assert "eth_sendBundle" not in poster.methods()


# ===================================================================================================== genuine reductions still go out
@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("why,txs", [("approve_then_repay", lambda: [approve(0), repay(1)]),
                                     ("repays_only", lambda: [repay(0), repay(1, legacy=True)]),
                                     ("morpho_repay", lambda: [signed(0, data=call("0x20b76e81", TOKEN, TOKEN, OTHER, OTHER,
                                                                                   86 * 10 ** 16, 10 ** 6, 0, ME, 288, 0))])])
def test_repay_only_bundle_goes_out_under_halt_and_disarmed_without_a_health_reading(name, why, txs):
    t, poster = relay_for(name)
    bid = build(t, txs())
    assert t.simulate(bid, risk_reducing=True).status == "SIMULATED_OK"
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "SENT" and "reduction_health_unproven" not in sent.detail, (why, sent)


@pytest.mark.parametrize("name", ["HALTED", "DISARMED"])
@pytest.mark.parametrize("hf,txs", [((str(11 * WAD // 10), str(15 * WAD // 10)), lambda: [approve(0), repay(1), full_withdraw(2)]),
                                    ((str(12 * WAD // 10), str(12 * WAD // 10)), lambda: [morpho_withdraw_all()]),
                                    ((hex(ALL), hex(ALL)), lp_exit)])            # no debt: HF is uint256 max before and after
def test_health_improving_unwind_goes_out_under_halt_and_disarmed(name, hf, txs):
    t, poster = relay_for(name, hf=hf)
    bid = build(t, txs())
    sim = t.simulate(bid, risk_reducing=True)
    assert sim.status == "SIMULATED_OK" and sim.detail["health_factor"] == {"before": str(int(hf[0], 0)),
                                                                            "after": str(int(hf[1], 0))}
    sent = t.send(bid, risk_reducing=True)
    assert sent.status == "SENT" and "reduction_unproven" not in sent.detail, sent
    assert poster.methods()[-1] == "eth_sendBundle"


def test_armed_withdrawal_without_a_health_reading_is_an_opening_not_a_waiver():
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
    relay = HostRelay(answers())
    fan = evm_fanout(relay, tmp_path, reduction_targets=TARGETS)
    out = fan.build_bundle([full_withdraw()], target_block=20_000_000, min_timestamp=0, max_timestamp=60).bundle_id
    rep = fan.build_bundle([approve(0), repay(1)], target_block=20_000_001, min_timestamp=0, max_timestamp=60).bundle_id
    (tmp_path / "GLOBAL_HALT").write_text("{}", encoding="utf-8")
    assert fan.simulate(out, risk_reducing=True).status == "SIMULATED_OK"
    assert fan.send(out, risk_reducing=True).code == "GLOBAL_HALT"
    assert fan.simulate(rep, risk_reducing=True).status == "SIMULATED_OK"
    res = fan.send(rep, risk_reducing=True)
    assert res.status == "SENT" and set(res.accepted_builders) == set(BUILDERS)
