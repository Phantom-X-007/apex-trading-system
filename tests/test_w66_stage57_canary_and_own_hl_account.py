"""W66 (lane-b): R-207 canary cap where Stage 5-7 openings are built, and R-210 Stage 5 on its own Hyperliquid account with its
hedge stop cancelled once the failed hedge is flat. In-memory venues only: no network, no keys, fixed PC clock."""
from __future__ import annotations

import functools
import json
from decimal import Decimal as D

import pytest

from apex.live import hl_universal_router as hl
from apex.live import mainnet_fleet_wiring as fleet
from apex.live import onchain_relay_transports as relay_mod
from apex.live import stage5_7_live_executors as X
from tests import test_wave60_b5_stage5_7_live_executors as B5

CANARY = {"APEX_MAINNET_MODE": "LIVE_MAINNET_CANARY"}
FULL = {"APEX_MAINNET_MODE": "LIVE_MAINNET_FULL"}
STAGE2 = "0x" + "a2" * 20                     # Stage 2's HL account
STAGE2_AGENT = "0x" + "a3" * 20               # Stage 2's API wallet
SUB = "0x" + "b5" * 20                        # Stage 5's own sub-account
SUB_AGENT = "0x" + "b6" * 20
STAGE5_HL_ACCOUNT = "APEX_STAGE5_HL_ACCOUNT"  # the owner-set name, pinned here as a literal
OWN_HL_FULL = {X.STAGE5_ARM_ENV: "1", **FULL, STAGE5_HL_ACCOUNT: SUB.upper().replace("0X", "0x")}   # case-normalised


def test_canary_cap_is_the_fleet_constant_not_a_copy():
    assert X.HARD_MAX_CANARY_ORDER_USD is fleet.HARD_MAX_CANARY_ORDER_USD == D("50")
    assert X.canary_mode(CANARY) and X.canary_mode({"APEX_MAINNET_MODE": "live_mainnet_canary"})     # a typo is not FULL
    assert X.canary_mode({"APEX_MAINNET_MODE": " LIVE_MAINNET_FULL"}) and not X.canary_mode(FULL)
    assert X.canary_mode({}) and X.canary_mode({"APEX_MAINNET_MODE": ""})              # P1-a: unset is the canary, never full size

    class Broken(dict):
        def get(self, *a):
            raise RuntimeError("env")
    assert X.canary_mode(Broken())                                           # unreadable: the canary applies


# ------------------------------------------------------------------------------------------------ R-207 Stage 5
def small_put(**kw):                         # 0.1 x 0.0030 BTC at $100k = $30 premium + $3 fee; hedge 0.0004 BTC ~ $40
    return B5.option_order(amount="0.1", limit_price=D("0.0030"), mark_price=D("0.0030"), **kw)


@pytest.mark.parametrize("order,delta,why", [
    (B5.option_order(), "-0.0004", "CANARY_ORDER_ABOVE_CAP"),                # $500 premium (the audit's p02 order)
    (small_put(), "-0.4", "CANARY_ORDER_ABOVE_CAP"),                         # tiny premium, $4,000 hedge: the hedge is an order too
    (small_put(underlying_price_usd=None), "-0.004", "CANARY_NOTIONAL_UNKNOWN"),
])
def test_stage5_canary_refuses_to_build_an_order_above_the_cap(tmp_path, order, delta, why):
    ex, rail, venue, router, _ = B5.stage5(tmp_path, hedge_position_reader=None)
    ex._env = {X.STAGE5_ARM_ENV: "1", **CANARY}
    r = ex.execute_option_with_hedge(order, option_delta=D(delta), hedge=B5.hedge_spec(qty_step=D("0.0001")), margin=B5.margin())
    assert r.status == "REFUSED" and why in r.reasons, r
    assert venue.calls == [] and router.orders == []


def test_stage5_canary_order_inside_the_cap_goes_and_full_mode_is_uncapped(tmp_path):
    ex, rail, venue, router, _ = B5.stage5(tmp_path)
    ex._env = {X.STAGE5_ARM_ENV: "1", **CANARY}
    r = ex.execute_option_with_hedge(small_put(), option_delta=D("-0.004"), hedge=B5.hedge_spec(qty_step=D("0.0001")),
                                     margin=B5.margin())
    assert r.status == "HEDGED" and router.orders[0].qty == D("0.0004"), r
    ex2, _, venue2, _, _ = B5.stage5(tmp_path / "full")
    ex2._env = {X.STAGE5_ARM_ENV: "1", **FULL}
    r = ex2.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "HEDGED" and len(venue2.sends()) == 1                 # full size stays on LIVE_MAINNET_FULL


# ------------------------------------------------------------------------------------------------ R-207 Stage 6
def test_stage6_canary_caps_each_leg_and_full_mode_does_not(tmp_path):
    a, b = B5.leg("polymarket", "YES", "0.40", "1000"), B5.leg("kalshi", "NO", "0.55", "1000")
    ex, rail, poly, kalshi = B5.stage6(tmp_path)
    ex._env = {X.STAGE6_ARM_ENV: "1", **CANARY}
    r = ex.execute_dutch_book_pair(a, b, shares=D("200"), cycle=B5.CYCLE, event_key="EVT-C")   # $80 and $110 + fee
    assert r.status == "REFUSED" and "CANARY_ORDER_ABOVE_CAP" in r.reasons and poly.calls == [] and kalshi.calls == []
    assert ex.execute_dutch_book_pair(a, b, shares=D("50"), cycle=B5.CYCLE, event_key="EVT-S").status == "PAIR_HEDGED"
    ex2, _, poly2, _ = B5.stage6(tmp_path / "full")
    ex2._env = {X.STAGE6_ARM_ENV: "1", **FULL}
    assert ex2.execute_dutch_book_pair(a, b, shares=D("200"), cycle=B5.CYCLE, event_key="EVT-F").status == "PAIR_HEDGED"


# ------------------------------------------------------------------------------------------------ R-207 Stage 7
@pytest.mark.parametrize("req_kw,tx_kw,why", [
    ({}, {}, "CANARY_ORDER_ABOVE_CAP"),                                      # $1,000 supply
    ({"amount_usd": "50", "max_slippage_bp": "10"}, {}, "CANARY_ORDER_ABOVE_CAP"),   # $50.05 with its worst-case slippage
    ({"amount_usd": "10"}, {"value_wei": 1}, "CANARY_NATIVE_VALUE_UNPRICED"),
    ({"amount_usd": None}, {}, "CANARY_NOTIONAL_UNKNOWN"),
])
def test_stage7_canary_refuses_to_build_an_opening_above_the_cap(tmp_path, req_kw, tx_kw, why):
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    r = ex.execute_open(B5.supply_req(**req_kw), [B5.tx(**tx_kw)], B5.WINDOW)
    assert r.status == "REFUSED" and why in r.reasons, r
    assert signer.signed == [] and poster.calls == []


def test_stage7_canary_opening_inside_the_cap_is_sent_and_reductions_are_never_capped(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    r = ex.execute_open(B5.supply_req(amount_usd="49", max_slippage_bp="10"), [B5.tx()], B5.WINDOW)
    assert r.status == relay_mod.STATE_SENT, r
    r = ex.execute_reduction({"action": "REPAY", "protocol": "aave_v3", "contract": B5.POOL, "intent_key": "rp-big",
                              "amount_usd": "25000"}, [B5.tx(data=B5.repay_data(), nonce=9)], B5.WINDOW)
    assert r.status == relay_mod.STATE_SENT, r


# ------------------------------------------------------------------------------------------------ R-210 Stage 5 own account
class HLBook:
    """A Hyperliquid account double for HLUniversalRouter: IOC openings fill `fill`, reduce-only orders fill in full, stops rest
    until cancelled by cloid."""

    def __init__(self, user=SUB, fill="0.1", signer=None):
        self.user_address, self.fill, self.book, self.cancels = user, D(fill), {}, []
        self._sign = signer

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        rec = self.book.get(cloid)
        return dict(rec) if rec else None

    def submit(self, order):
        if order["kind"] == "stop_loss":
            rec = {"status": "resting", "filled_qty": "0", "kind": "stop_loss"}
        elif order["reduce_only"]:
            rec = {"status": "filled", "filled_qty": str(order["qty"])}
        else:
            rec = {"status": "partially_filled" if self.fill < D(order["qty"]) else "filled", "filled_qty": str(self.fill)}
        self.book[order["cloid"]] = rec
        return dict(rec)

    def cancel_by_cloid(self, venue, symbol, cloid):
        self.cancels.append(cloid)
        if cloid in self.book:
            self.book[cloid]["status"] = "canceled"
        return {"status": "canceled"}

    def resting_stops(self):
        return [c for c, r in self.book.items() if r.get("kind") == "stop_loss" and r["status"] == "resting"]


class Agent:
    def __init__(self, address):
        self.address = address

    def __call__(self, action, nonce, vault=None):
        raise AssertionError("never signs in these tests")


def hl_adapter(tmp_path, venue):
    pol = hl.StrategyPolicy("stage5_delta_hedge", "vol", frozenset({hl.VENUE_HL}), D("1000000"), D("2"), proof_gate_passed=True,
                            dsr=D("1.2"), pbo=D("0.2"), forward_record_verified=True)
    router = hl.HLUniversalRouter({"stage5_delta_hedge": pol}, tmp_path / "hl.jsonl", universe={hl.VENUE_HL: ["BTC"]},
                                  transport=venue, armed=True, clock=B5.Clock())
    router.set_margin(hl.VENUE_HL, hl.MarginSnapshot(D("1000000"), D("0"), B5.NOW))
    return X.HLRouterDeltaHedge(router)


def test_stage5_on_the_stage2_hl_account_is_refused(tmp_path):
    # the audit's case A: Stage 2 trades this HL account (the launcher's HL_MAINNET_ADDRESS); Stage 5 must not be built on it
    env = {X.STAGE5_ARM_ENV: "1", "HL_MAINNET_ADDRESS": STAGE2}
    rail = B5.drb.DeribitOptionsRail(tmp_path / "e.json", proof_gate_passed=True, env={}, now_ms=B5.Clock())
    with pytest.raises(X.ExecutorConfigError, match="STAGE5_ON_STAGE2_HL_ACCOUNT"):
        X.DeribitVolLiveExecutor(rail, B5.FakeDeribit(), hl_adapter(tmp_path, HLBook(user="0x" + "A2" * 20)), env=env)


@pytest.mark.parametrize("venue_kw,reader,cfg,why", [
    ({"user": STAGE2}, None, {"address": STAGE2, "agent_address": STAGE2_AGENT}, "STAGE5_ON_STAGE2_HL_ACCOUNT"),
    ({"signer": Agent(STAGE2_AGENT)}, None, {"address": STAGE2, "agent_address": STAGE2_AGENT}, "STAGE5_ON_STAGE2_HL_ACCOUNT"),
    ({"signer": lambda a, n, v=None: {}}, None, {}, "STAGE5_HL_ACCOUNT_UNVERIFIABLE"),     # a wrapper hides the API wallet
    ({"user": "not-an-address"}, None, {}, "STAGE5_HL_ACCOUNT_UNVERIFIABLE"),
    ({}, None, "{not json", "STAGE2_HL_ACCOUNT_UNREADABLE"),
    ({}, type("R", (), {"user": STAGE2, "__call__": lambda self, s: D(0)})(), {"address": STAGE2},
     "HEDGE_POSITION_READER_NOT_STAGE5_ACCOUNT"),
])
def test_stage5_hl_account_must_be_its_own_and_readable(tmp_path, venue_kw, reader, cfg, why):
    path = tmp_path / "config.json"
    path.write_text(cfg if isinstance(cfg, str) else json.dumps(cfg), encoding="utf-8")
    with pytest.raises(X.ExecutorConfigError, match=why):
        B5.stage5(tmp_path, router=hl_adapter(tmp_path, HLBook(**venue_kw)), hedge_position_reader=reader, stage2_config=path)


def test_stage5_on_its_own_sub_account_and_api_wallet_is_accepted(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"address": STAGE2, "agent_address": STAGE2_AGENT}), encoding="utf-8")
    reader = type("R", (), {"user": SUB, "__call__": lambda self, s: D(0)})()
    ex, *_ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, HLBook(signer=Agent(SUB_AGENT))), hedge_position_reader=reader,
                       stage2_config=path)
    assert ex.hedge_router.hl_identity() == (SUB, SUB_AGENT, True)


def test_stage5_failed_hedge_cancels_its_stop_once_the_hedge_is_flat(tmp_path):
    venue = HLBook(fill="0.1")                                               # 0.1 of a 0.4 hedge: outside tolerance
    ex, rail, deribit, router, _ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, venue), stage2_config=tmp_path / "none.json")
    ex._env = OWN_HL_FULL
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "HEDGE_FAILED_UNWOUND" and "HEDGE_STOP_CANCELLED" in r.reasons, r
    assert venue.resting_stops() == [] and len(venue.cancels) == 1          # the router's "sl" child is gone with the hedge
    assert rail.halted()


def test_stage5_hedge_stop_is_kept_while_the_hedge_cannot_be_accounted_for(tmp_path):
    class Timeout(HLBook):
        def submit(self, order):
            if order["kind"] == "order" and not order["reduce_only"]:
                super().submit(order)
                raise TimeoutError("socket died")                            # landed, but the answer was lost
            return super().submit(order)

        def lookup_order_by_cloid(self, venue, symbol, cloid):
            rec = self.book.get(cloid)
            return dict(rec) if rec and rec.get("kind") == "stop_loss" else None   # orderStatus knows only the stop

    venue = Timeout(fill="0.4")
    ex, rail, deribit, router, _ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, venue), stage2_config=tmp_path / "none.json")
    ex._env = OWN_HL_FULL
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "HEDGE_FAILED_UNWIND_INCOMPLETE" and "HEDGE_POSITION_UNREADABLE" in r.reasons, r
    assert len(venue.resting_stops()) == 1 and venue.cancels == []          # a hedge that may be open keeps its stop


# ------------------------------------------------------------------------------------------------ review fix P1-a: unset is canary
def test_unset_mainnet_mode_is_the_canary_not_full_size(tmp_path):
    # the review's probe: APEX_MAINNET_MODE unset, Stage 7 armed, a $1,000 supply was SENT
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1"}
    r = ex.execute_open(B5.supply_req(), [B5.tx()], B5.WINDOW)
    assert r.status == "REFUSED" and "CANARY_ORDER_ABOVE_CAP" in r.reasons, r
    assert signer.signed == [] and "eth_sendBundle" not in poster.calls
    ex5, _, venue5, router5, _ = B5.stage5(tmp_path / "s5")
    ex5._env = {X.STAGE5_ARM_ENV: "1"}
    r = ex5.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "REFUSED" and "CANARY_ORDER_ABOVE_CAP" in r.reasons and venue5.calls == [] and router5.orders == []


# ------------------------------------------------------------------------------------------------ review fix P1-b: canary session
def test_canary_session_limits_are_the_fleet_defaults_not_copies():
    assert X.CANARY_SESSION_USD is fleet.DEFAULT_CANARY_SESSION_USD
    assert X.CANARY_SESSION_OPENINGS is fleet.DEFAULT_CANARY_ORDERS_PER_RAIL
    pol = fleet.MicroCanaryPolicy()
    assert (pol.max_session_notional_usd, pol.max_orders_per_rail) == (X.CANARY_SESSION_USD, X.CANARY_SESSION_OPENINGS)


def test_stage7_canary_session_stops_the_third_opening_and_never_a_reduction(tmp_path):
    # the review's probe: five $49 Stage 7 openings in one cycle all went out
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    got = [ex.execute_open(B5.supply_req(amount_usd="49", max_slippage_bp="10", intent_key=f"supply-{i}"), [B5.tx(nonce=7 + i)],
                           B5.WINDOW) for i in range(5)]
    assert [r.status for r in got] == [relay_mod.STATE_SENT] * 2 + ["REFUSED"] * 3, got
    assert "CANARY_ORDER_COUNT_EXCEEDED" in got[2].reasons and "CANARY_SESSION_CAP_EXCEEDED" in got[2].reasons
    assert poster.calls.count("eth_sendBundle") == 2 and ex.canary_session.openings == 2
    r = ex.execute_reduction({"action": "REPAY", "protocol": "aave_v3", "contract": B5.POOL, "intent_key": "rp-after",
                              "amount_usd": "25000"}, [B5.tx(data=B5.repay_data(), nonce=20)], B5.WINDOW)
    assert r.status == relay_mod.STATE_SENT and ex.canary_session.openings == 2, r      # a reduction never counts or waits


def test_stage7_canary_session_notional_refuses_before_the_count_does(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    assert ex.execute_open(B5.supply_req(amount_usd="45", intent_key="s-1"), [B5.tx()], B5.WINDOW).status == relay_mod.STATE_SENT
    assert ex.canary_session.notional == D("45.045")
    r = ex.execute_open(B5.supply_req(amount_usd="49", max_slippage_bp="0", intent_key="s-2"), [B5.tx(nonce=8)], B5.WINDOW)
    assert r.status == relay_mod.STATE_SENT, r                                # $94.045 <= $100
    ex2, _, _, poster2, _, _, _ = B5.stage7(tmp_path / "b")
    ex2._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    ex2.canary_session.count(D("60"))
    r = ex2.execute_open(B5.supply_req(amount_usd="45", intent_key="s-3"), [B5.tx()], B5.WINDOW)
    assert r.status == "REFUSED" and r.reasons == ("CANARY_SESSION_CAP_EXCEEDED",), r     # one opening counted, $60 + $45.045
    assert "eth_sendBundle" not in poster2.calls


def test_stage6_canary_session_caps_open_notional_across_pairs(tmp_path):
    # the review's probe: six Stage 6 pairs under CANARY left $290.22 open
    a, b = B5.leg("polymarket", "YES", "0.40", "1000"), B5.leg("kalshi", "NO", "0.55", "1000")
    ex, rail, poly, kalshi = B5.stage6(tmp_path)
    ex._env = {X.STAGE6_ARM_ENV: "1", **CANARY}
    got = [ex.execute_dutch_book_pair(a, b, shares=D("50"), cycle=B5.CYCLE, event_key=f"EVT-{i}") for i in range(6)]
    assert [r.status for r in got] == ["PAIR_HEDGED"] * 2 + ["REFUSED"] * 4, got
    assert ex.total_notional() == D("96.74") <= X.CANARY_SESSION_USD and len(poly.sends()) == len(kalshi.sends()) == 2
    ex2, _, poly2, _ = B5.stage6(tmp_path / "b")
    ex2._env = {X.STAGE6_ARM_ENV: "1", **CANARY}
    assert ex2.execute_dutch_book_pair(a, b, shares=D("60"), cycle=B5.CYCLE, event_key="EVT-A").status == "PAIR_HEDGED"
    r = ex2.execute_dutch_book_pair(a, b, shares=D("50"), cycle=B5.CYCLE, event_key="EVT-B")    # $58.06 open + $48.37 > $100
    assert r.status == "REFUSED" and r.reasons == ("CANARY_SESSION_CAP_EXCEEDED",) and len(poly2.sends()) == 1, r


def test_stage5_canary_session_counts_option_and_hedge_and_flatten_is_never_refused(tmp_path):
    ex, rail, venue, router, _ = B5.stage5(tmp_path)
    ex._env = {X.STAGE5_ARM_ENV: "1", **CANARY}
    spec = B5.hedge_spec(qty_step=D("0.0001"))
    assert ex.execute_option_with_hedge(small_put(), option_delta=D("-0.004"), hedge=spec, margin=B5.margin()).status == "HEDGED"
    assert ex.canary_session.openings == 1 and D("70") < ex.canary_session.notional < D("75")    # $33 option + ~$40 hedge
    r = ex.execute_option_with_hedge(small_put(strike=91000), option_delta=D("-0.004"), hedge=spec, margin=B5.margin())
    assert r.status == "REFUSED" and r.reasons == ("CANARY_SESSION_CAP_EXCEEDED",) and len(venue.sends()) == 1, r
    fr = ex.flatten_all("flat-canary")
    assert fr.errors == () and fr.options and fr.options[0].payload["reduce_only"] is True
    assert ex.book() == ((), ()) and ex.canary_session.openings == 1


def test_openings_in_full_mode_still_count_toward_a_later_canary(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = B5.stage7(tmp_path)
    ex._env = {X.STAGE7_ARM_ENV: "1", **FULL}
    for i in range(2):
        assert ex.execute_open(B5.supply_req(intent_key=f"full-{i}"), [B5.tx(nonce=7 + i)], B5.WINDOW).status == relay_mod.STATE_SENT
    ex._env = {X.STAGE7_ARM_ENV: "1", **CANARY}
    r = ex.execute_open(B5.supply_req(amount_usd="10", intent_key="c-1"), [B5.tx(nonce=9)], B5.WINDOW)
    assert r.status == "REFUSED" and "CANARY_ORDER_COUNT_EXCEEDED" in r.reasons, r


# ------------------------------------------------------------------------------------------------ review fix P2-b: wrapped routers
@pytest.mark.parametrize("wrap", [
    lambda h: (lambda order: h(order)),                                      # a lambda wrapping HLRouterDeltaHedge
    lambda h: functools.partial(X.HLRouterDeltaHedge.__call__, h),           # a partial: no hl_identity of its own
    lambda h: type("Plain", (), {"__call__": lambda self, o: h(o)})(),       # an undeclared callable class
])
def test_stage5_hedge_router_that_is_not_hl_router_nor_declared_is_refused(tmp_path, wrap):
    hl_router = hl_adapter(tmp_path, HLBook(user=STAGE2))                    # on Stage 2's account: the wrapper hid it before
    with pytest.raises(X.ExecutorConfigError, match="HEDGE_ROUTER_UNDECLARED"):
        B5.stage5(tmp_path, router=wrap(hl_router), stage2_config=tmp_path / "none.json")


def test_stage5_hl_position_reader_must_expose_its_account(tmp_path):
    def anonymous_reader(symbol):
        return D(0)
    with pytest.raises(X.ExecutorConfigError, match="HEDGE_POSITION_READER_ACCOUNT_UNKNOWN"):
        B5.stage5(tmp_path, router=hl_adapter(tmp_path, HLBook()), hedge_position_reader=anonymous_reader,
                  stage2_config=tmp_path / "none.json")
    reader = type("R", (), {"user_address": SUB, "__call__": lambda self, s: D(0)})()
    ex, *_ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, HLBook()), hedge_position_reader=reader,
                       stage2_config=tmp_path / "none.json")
    assert ex.hedge_position_reader is reader


def test_stage5_declared_non_hl_hedge_router_is_accepted(tmp_path):
    def deribit_perp(order):
        return {"status": "FILLED", "filled_qty": order.qty}
    deribit_perp.hedge_venue = "deribit"
    ex, *_ = B5.stage5(tmp_path, router=deribit_perp, hedge_position_reader=lambda s: D(0))
    assert ex.declared_account_reasons() == []


# ------------------------------------------------------------------------------------------------ review fix P2-a: declared account
@pytest.mark.parametrize("declared,why", [(None, "STAGE5_HL_ACCOUNT_UNSET"), ("  ", "STAGE5_HL_ACCOUNT_UNSET"),
                                          (STAGE2, "STAGE5_HL_ACCOUNT_MISMATCH"), ("0x" + "c7" * 20, "STAGE5_HL_ACCOUNT_MISMATCH")])
def test_stage5_on_hl_needs_the_owner_declared_account(tmp_path, declared, why):
    # the owner's PC today: Stage 2's config.json has empty address / agent_address, so the "not Stage 2" check proves nothing
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"address": "", "agent_address": ""}), encoding="utf-8")
    venue = HLBook(fill="0.4")
    ex, rail, deribit, router, _ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, venue), stage2_config=path)
    ex._env = {X.STAGE5_ARM_ENV: "1", **FULL, **({STAGE5_HL_ACCOUNT: declared} if declared is not None else {})}
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "REFUSED" and why in r.reasons and deribit.calls == [] and venue.book == {}, r


def test_stage5_on_hl_with_the_declared_account_trades(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"address": "", "agent_address": ""}), encoding="utf-8")
    venue = HLBook(fill="0.4")
    ex, rail, deribit, router, _ = B5.stage5(tmp_path, router=hl_adapter(tmp_path, venue), stage2_config=path)
    ex._env = OWN_HL_FULL
    r = ex.execute_option_with_hedge(B5.option_order(), option_delta=D("-0.4"), hedge=B5.hedge_spec(), margin=B5.margin())
    assert r.status == "HEDGED" and len(deribit.sends()) == 1, r
