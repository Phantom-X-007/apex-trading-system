"""W66 (lane-b) R-209: a Stage 7 reduction is bound to its ACTION before anything is signed. The never-blocked path (disarmed,
HALT, GLOBAL_HALT) keeps real reductions and refuses everything else as TX_NOT_A_REDUCTION. In-memory relay, no network, no keys."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from apex.live import onchain_relay_transports as relay_mod
from apex.live import stage5_7_live_executors as X
from tests import test_wave60_b5_stage5_7_live_executors as B5

AAVE_BORROW = "0xa415bcad"                    # borrow(address,uint256,uint256,uint16,address)
HALTED = {"armed": False, "rail_armed": False, "relay_armed": False, "halt": True}


def borrow(nonce=11):
    return B5.tx(data=AAVE_BORROW + B5._word(B5.TOKEN) + B5._word(10 ** 12) + B5._word(2) + B5._word(0) + B5._word(B5.SENDER),
                 nonce=nonce)


def full_withdraw(nonce=11):
    return B5.tx(data=B5.withdraw_data(amount=X.MAX_UINT256), nonce=nonce)   # Aave: max = all of the collateral


def req(action, key):
    return {"action": action, "protocol": "aave_v3", "contract": B5.POOL, "intent_key": key, "amount_usd": "2500"}


def stage7(tmp_path, debt=None, **kw):
    ex, rail, relay, poster, signer, sim, clock = B5.stage7(tmp_path, **kw)
    ex._debt_reader = debt
    return ex, relay, poster, signer


def test_repay_that_borrows_is_never_signed_while_disarmed_and_halted(tmp_path):
    ex, relay, poster, signer = stage7(tmp_path, **HALTED)
    assert ex.halted() and not ex.armed()
    r = ex.execute_reduction(req("REPAY", "rp-borrow"), [B5.approve(10 ** 6, nonce=10), borrow()], B5.WINDOW)
    assert r.status == "REFUSED" and r.reasons == (f"TX_NOT_A_REDUCTION:REPAY:1:{AAVE_BORROW}",), r
    tele = X.HealthTelemetry("aave_v3", B5.POOL, B5.D("1.1"), B5.NOW)
    r = ex.check_and_deleverage(tele, B5.deleverage_plan(action="DELEVERAGE", txs=(B5.approve(10 ** 6, nonce=10), borrow())))
    assert r.status == "DELEVERAGE_PLAN_INVALID" and r.reasons[0].startswith("TX_NOT_A_REDUCTION:DELEVERAGE:1:"), r
    assert signer.signed == [] and poster.calls == []
    r = ex.check_and_deleverage(tele, B5.deleverage_plan())                 # the real repay still goes, disarmed and halted
    assert r.status == relay_mod.STATE_SENT, r


@pytest.mark.parametrize("action,txs", [
    ("REPAY", lambda: [B5.tx(data=B5.withdraw_data(), nonce=11)]),          # a withdraw labelled REPAY
    ("WITHDRAW", lambda: [B5.tx(data=B5.repay_data(), nonce=11)]),          # wrong action for the bytes: refused, never guessed
    ("REPAY", lambda: [B5.tx(data=B5.repay_data(on_behalf="0x" + "ee" * 20), nonce=11)]),   # relay call policy: onBehalfOf
    ("REPAY", lambda: [B5.tx(nonce=11)]),                                    # supply(...) as a REPAY
])
def test_bytes_that_are_not_the_named_reduction_are_refused(tmp_path, action, txs):
    ex, relay, poster, signer = stage7(tmp_path, **HALTED)
    r = ex.execute_reduction(req(action, "rd-1"), txs(), B5.WINDOW)
    assert r.status == "REFUSED" and r.reasons[0].startswith("TX_NOT_A_REDUCTION:"), r
    assert signer.signed == []


def test_full_collateral_withdrawal_with_debt_open_is_never_signed_while_halted(tmp_path):
    reads = []
    ex, relay, poster, signer = stage7(tmp_path, debt=lambda *a: reads.append(a) or 10 ** 8, **HALTED)
    r = ex.execute_reduction(req("WITHDRAW", "wd-full"), [full_withdraw()], B5.WINDOW)
    assert r.status == "REFUSED" and r.reasons == ("TX_NOT_A_REDUCTION:WITHDRAW_WITH_DEBT_OPEN",), r
    assert reads == [("aave", B5.POOL.lower(), "", B5.SENDER.lower())]
    tele = X.HealthTelemetry("aave_v3", B5.POOL, B5.D("1.1"), B5.NOW)
    r = ex.check_and_deleverage(tele, B5.deleverage_plan(action="WITHDRAW", txs=(full_withdraw(),)))
    assert r.status == "DELEVERAGE_PLAN_INVALID" and r.reasons == ("TX_NOT_A_REDUCTION:WITHDRAW_WITH_DEBT_OPEN",), r
    # repay then withdraw in one bundle is still a withdrawal with debt open at read time: REPAY first, withdraw after
    r = ex.execute_reduction(req("DELEVERAGE", "dl-1"), [B5.approve(10 ** 6, nonce=10), B5.tx(data=B5.repay_data()),
                                                         full_withdraw(nonce=12)], B5.WINDOW)
    assert r.reasons == ("TX_NOT_A_REDUCTION:WITHDRAW_WITH_DEBT_OPEN",), r
    assert signer.signed == [] and poster.calls == []


@pytest.mark.parametrize("reader,why", [
    (None, "WITHDRAW_DEBT_UNPROVEN:NO_DEBT_READER"),
    (lambda *a: (_ for _ in ()).throw(ConnectionError("rpc")), "WITHDRAW_DEBT_UNPROVEN:READ_FAILED"),
    (lambda *a: "0", "WITHDRAW_DEBT_UNPROVEN:READ_MALFORMED"),
    (lambda *a: False, "WITHDRAW_DEBT_UNPROVEN:READ_MALFORMED"),
])
def test_unprovable_withdrawal_is_never_signed(tmp_path, reader, why):
    ex, relay, poster, signer = stage7(tmp_path, debt=reader)
    r = ex.execute_reduction(req("WITHDRAW", "wd-u"), [full_withdraw()], B5.WINDOW)
    assert r.status == "REFUSED" and r.reasons == (f"TX_NOT_A_REDUCTION:{why}",) and signer.signed == []


def test_withdrawal_with_no_debt_and_lp_exit_are_signed(tmp_path):
    ex, relay, poster, signer = stage7(tmp_path, debt=lambda *a: 0)
    assert ex.execute_reduction(req("WITHDRAW", "wd-ok"), [full_withdraw()], B5.WINDOW).status == relay_mod.STATE_SENT
    # the relay's own N-006 rule still decides while halted: with no own-RPC health_reader it refuses the waiver (never sent)
    ex2, relay2, poster2, signer2 = stage7(tmp_path / "h", debt=lambda *a: 0, **HALTED)
    r = ex2.execute_reduction(req("WITHDRAW", "wd-h"), [full_withdraw()], B5.WINDOW)
    assert len(signer2.signed) == 1 and "eth_sendBundle" not in poster2.calls, r


def test_owner_allowlist_extra_can_never_carry_a_borrow(tmp_path):
    ex, rail, relay, poster, signer, sim, clock = B5.stage7(tmp_path, **HALTED)
    ex.relay = B5.make_relay(B5.FakeRelay(), armed=False, reduction_allowlist=[(B5.POOL, AAVE_BORROW)])
    assert (B5.POOL.lower(), AAVE_BORROW) in ex.relay.reduction_allowlist and ex.relay.reduction_problem(
        [(B5.POOL, 0, borrow().data)]) is None                                # the relay alone would prove it
    r = ex.execute_reduction(req("WITHDRAW", "wd-x"), [borrow()], B5.WINDOW)
    assert r.reasons == (f"TX_NOT_A_REDUCTION:WITHDRAW:0:{AAVE_BORROW}",) and signer.signed == []


@pytest.mark.parametrize("policy", [SimpleNamespace(allow_any_call=True, allowed_calls=frozenset()),
                                    SimpleNamespace(allow_any_call=False, allowed_calls=frozenset())])
def test_signer_whose_call_policy_signs_anything_is_refused(tmp_path, policy):
    signer = B5.Signer()
    signer.call_policy = policy
    rail = B5.defi.DefiYieldClmmRail(tmp_path / "d.json", halt_path=None)
    with pytest.raises(X.ExecutorConfigError, match="call_policy"):
        X.DefiClmmYieldLiveExecutor(rail, B5.make_relay(B5.FakeRelay()), tx_signer=signer, eth_call_simulator=B5.Simulator())
    signer.call_policy = SimpleNamespace(allow_any_call=False, allowed_calls=frozenset({(B5.POOL, "0x573ade81")}))
    X.DefiClmmYieldLiveExecutor(rail, B5.make_relay(B5.FakeRelay()), tx_signer=signer, eth_call_simulator=B5.Simulator())
