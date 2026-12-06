"""Wave 60 PR-B5: Stage 5 (Deribit options + atomic perp delta hedge), Stage 6 (prediction-market Dutch-book pairs) and Stage 7 (DeFi
CLMM / yield on-chain) live executors.

Everything runs against in-memory venues and a fake JSON-RPC poster: no network, no real clock (a fixed PC-clock value in ms).
Positive paths plus the adversarial ones the executors exist for: the naked-short block, hedge failure -> rail HALT + option unwind,
unblockable flatten, fee-aware Dutch-book refusal, thinner-leg-first, leg-2 failure -> leg-1 exit, partial-fill scaling, the mandatory
eth_call simulation, the infinite-approval block, HF emergency deleverage while DISARMED and HALTED, and CLMM out-of-range rebalance.
"""
from __future__ import annotations

import ast
import hashlib
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from eth_account import Account
from eth_utils import to_checksum_address

from apex.live import defi_yield_clmm_exec as defi
from apex.live import deribit_options_exec as drb
from apex.live import hl_universal_router as hl
from apex.live import onchain_relay_transports as relay_mod
from apex.live import prediction_markets_exec as pmx
from apex.live import stage5_7_live_executors as X
from apex.live.deribit_mt5_pred_transports import DERIBIT_TESTNET_URL, DeribitV2SignedTransport
from tests.test_live_reachability import compute_live_reachable

ROOT = Path(__file__).resolve().parents[1]
MODULE = "apex/live/stage5_7_live_executors.py"
NOW = 1_800_000_000_000                       # 2027-01-15 08:00 UTC on the PC clock
EXPIRY = date(2027, 3, 26)
CYCLE = "2027-01-15T08"


class Clock:
    def __init__(self, t: int = NOW) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


# ===================================================================================================== module posture
def test_module_is_disarmed_mainnet_only_and_not_live_reachable():
    assert X.LIVE_ORDER_CAPABLE is False and X.STRICT_MAINNET_ONLY is True
    assert MODULE not in compute_live_reachable(ROOT)
    tree = ast.parse((ROOT / MODULE).read_text(encoding="utf-8"))
    flags = [s for s in tree.body if isinstance(s, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "LIVE_ORDER_CAPABLE" for t in s.targets)]
    assert len(flags) == 1 and flags[0].value.value is False
    assert [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, float)] == []
    args = {a.arg for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) for a in n.args.args + n.args.kwonlyargs}
    assert not any("private_key" in a or "secret" in a or "mnemonic" in a for a in args)
    assert X.MAINNET_CHAIN_IDS == frozenset({1, 10, 8453, 42161, 999})


def test_num_refuses_float_bool_nan_and_inf():
    for bad in (0.1, True, "nan", "inf", D("NaN"), None, object()):
        with pytest.raises(X.ExecutorInputError):
            X.num(bad, "x")
    assert X.num("0.10", "x") == D("0.10") and X.num(3, "x") == D(3)


# ===================================================================================================== Stage 5 fixtures
class FakeDeribit:
    """Fills `fill` of each order at once (below 1 it rests "open"); cancel freezes what filled. Records every call in order."""

    def __init__(self, fill=D(1), accept=True):
        self.fill, self.accept = fill, accept
        self.book: dict = {}
        self.calls: list = []

    def lookup(self, cloid):
        self.calls.append(("lookup", cloid))
        rec = self.book.get(cloid)
        return dict(rec) if rec else None

    def send(self, payload):
        self.calls.append(("send", dict(payload)))
        amount = D(payload["amount"])
        filled = amount * self.fill if self.accept else D(0)
        status = ("filled" if self.fill >= 1 else "open") if self.accept else "rejected"
        rec = {"status": status, "instrument_name": payload["instrument_name"], "direction": payload["side"],
               "filled_amount": str(filled), "amount": str(amount), "reduce_only": payload["reduce_only"]}
        if self.accept:
            self.book[payload["cloid"]] = rec
        return {"accepted": self.accept, **rec}

    def cancel(self, cloid):
        self.calls.append(("cancel", cloid))
        if cloid in self.book:
            self.book[cloid]["status"] = "cancelled"
        return {"accepted": True}

    def sends(self):
        return [c[1] for c in self.calls if c[0] == "send"]


class FakeHedgeRouter:
    hedge_venue = "deribit"                    # a declared non-HL hedge (I9): no HL account to check

    def __init__(self, answers=None, clock=None, advance_ms=0):
        self.answers = list(answers or [])
        self.orders: list = []
        self.clock, self.advance_ms = clock, advance_ms

    def __call__(self, order):
        self.orders.append(order)
        if self.clock is not None:
            self.clock.t += self.advance_ms
        ans = self.answers.pop(0) if self.answers else {"status": "FILLED", "filled_qty": order.qty}
        if isinstance(ans, Exception):
            raise ans
        if callable(ans):
            return ans(order)
        return ans


# these suites test full-size behaviour: an unset APEX_MAINNET_MODE is the canary (I8), so FULL is explicit
FULL_MODE = {"APEX_MAINNET_MODE": "LIVE_MAINNET_FULL"}


def option_order(side="BUY", amount="1", option_type="P", strike=90000, **kw):
    base = dict(leg=drb.OptionLeg("BTC", EXPIRY, strike, option_type), side=side, amount=amount, cycle=CYCLE,
                limit_price=D("0.0050"), mark_price=D("0.0050"), mark_iv=D("0.55"), underlying_price_usd=D("100000"),
                quote_recv_ms=NOW - 100)
    base.update(kw)
    return drb.OptionOrder(**base)


def hedge_spec(**kw):
    base = dict(symbol="BTC", qty_step=D("0.001"), price=D("100000"), bid=D("99990"), ask=D("100010"), quote_recv_ms=NOW - 50)
    base.update(kw)
    return X.HedgeSpec(**base)


def margin(**kw):
    base = dict(equity_usd=D("100000"), initial_margin_usd=D("10000"), maintenance_margin_usd=D("5000"), recv_ms=NOW - 1000)
    base.update(kw)
    return X.PortfolioMargin(**base)


def stage5(tmp_path, *, venue=None, router=None, armed=True, clock=None, **kw):
    clock = clock or Clock()
    venue = venue if venue is not None else FakeDeribit()
    rail = drb.DeribitOptionsRail(tmp_path / "drb.json", proof_gate_passed=True, env={"APEX_DERIBIT_LIVE_ARMED": "1"}, now_ms=clock)
    router = router if router is not None else FakeHedgeRouter()
    ex = X.DeribitVolLiveExecutor(rail, venue, router, env={X.STAGE5_ARM_ENV: "1", **FULL_MODE} if armed else {}, now_ms=clock, **kw)
    return ex, rail, venue, router, clock


# ===================================================================================================== Stage 5 tests
def test_stage5_naked_short_refused_unconditionally_before_the_rail(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path)
    r = ex.execute_option_with_hedge(option_order(side="SELL"), option_delta=D("-0.3"), hedge=hedge_spec(), margin=margin())
    assert r.status == "REFUSED" and "NAKED_SHORT_BLOCKED" in r.reasons
    assert venue.calls == [] and router.orders == []
    # a wing id with no wing leg is still naked
    r = ex.execute_option_with_hedge(option_order(side="SELL", defined_risk_wing_id="apxwing"), option_delta=D("-0.3"),
                                     hedge=hedge_spec(), margin=margin())
    assert "NAKED_SHORT_BLOCKED" in r.reasons and venue.calls == []


def test_stage5_option_fill_dispatches_exact_delta_hedge(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4123"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED", r
    assert r.filled_contracts == D("1") and r.position_delta == D("-0.4123")
    assert len(router.orders) == 1
    h = router.orders[0]
    assert (h.side, h.qty, h.reduce_only) == ("BUY", D("0.412"), False)       # rounded DOWN onto the 0.001 lot
    assert isinstance(h.qty, D) and r.unhedged_delta_residual == D("-0.0003")
    assert h.nonce.startswith(r.option.cloid)                                 # deterministic child of the option's cloid
    opts, hedges = ex.book()
    assert opts[0].amount == D("1") and hedges[0].qty == D("0.412") and hedges[0].side == "BUY"
    assert not rail.halted()
    events = [rec["event"] for rec in rail.journal.records()]
    assert events.index("EXEC5_PLAN") < events.index("INTENT") < events.index("EXEC5_HEDGED")


def test_stage5_short_call_leg_hedges_the_other_way_with_multiplier(tmp_path):
    ex, *_ = stage5(tmp_path, contract_multiplier=D("10"))
    sells = []

    def capture(order):
        sells.append(order)
        return {"status": "FILLED", "filled_qty": order.qty}

    ex.hedge_router = capture
    venue = ex.transport
    wing_leg = drb.OptionLeg("BTC", EXPIRY, 111000, "C")
    wing = option_order(option_type="C", strike=111000)
    wid = ex.rail.cloid(wing)
    venue.book[wid] = {"status": "filled", "instrument_name": drb.instrument_name(wing_leg), "direction": "BUY",
                       "filled_amount": "2", "amount": "2", "reduce_only": False}
    short = option_order(side="SELL", option_type="C", strike=110000, limit_price=D("0.0050"), wing=wing_leg,
                         defined_risk_wing_id=wid, amount="0.5")
    r = ex.execute_option_with_hedge(short, option_delta=D("0.25"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED", r
    # short 0.5 calls of delta 0.25 x 10 = -1.25 delta -> BUY 1.25 on the perp
    assert r.position_delta == D("-1.250") and sells[0].side == "BUY" and sells[0].qty == D("1.250")


def test_stage5_partial_fill_cancels_remainder_then_hedges_only_what_filled(tmp_path):
    venue = FakeDeribit(fill=D("0.5"))
    seen_at_hedge = []

    def hedge(order):
        seen_at_hedge.append([c[0] for c in venue.calls])
        return {"status": "FILLED", "filled_qty": order.qty}

    hedge.hedge_venue = "deribit"
    ex, rail, venue, router, _ = stage5(tmp_path, venue=venue, router=hedge)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED" and r.filled_contracts == D("0.5") and r.hedge_qty == D("0.200")
    assert "cancel" in seen_at_hedge[0]                                      # the resting remainder was cancelled BEFORE the hedge


def test_stage5_hedge_refused_latches_halt_and_unwinds_the_filled_option(tmp_path):
    router = FakeHedgeRouter([{"status": "REJECTED", "filled_qty": "0"}])
    ex, rail, venue, router, _ = stage5(tmp_path, router=router)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGE_FAILED_UNWOUND", r
    assert rail.halted() and ex.halted() and r.halted
    unwind = venue.sends()[-1]
    assert unwind["side"] == "SELL" and unwind["reduce_only"] is True and D(unwind["amount"]) == D("1")
    assert unwind["type"] == "market" and unwind["risk_action"] == "HALT"
    assert r.unhedged_delta_residual == D("-0.4") and r.hedge_fill_known is True and r.unwind_confirmed is True
    assert len(router.orders) == 1                                           # nothing filled: no hedge take-back
    failed = [rec for rec in rail.journal.records() if rec["event"] == "EXEC5_HEDGE_FAILED"]
    assert failed and D(failed[0]["data"]["unhedged_delta_residual"]) == D("-0.4")
    # and the next opening is refused (HALT latched)
    r2 = ex.execute_option_with_hedge(option_order(cycle="c2"), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r2.status == "REFUSED" and "HALTED" in r2.reasons


class LookupHedgeRouter(FakeHedgeRouter):
    """A hedge router that also answers lookups by nonce (as HLRouterDeltaHedge does through the HL transport)."""

    def __init__(self, answers=None, records=None):
        super().__init__(answers)
        self.records = dict(records or {})
        self.lookups: list = []

    def lookup(self, order, answer):
        self.lookups.append(order.nonce)
        return self.records.get(order.nonce)


def test_stage5_already_at_venue_hedge_is_looked_up_not_torn_down(tmp_path):
    # crash-retry: the router answers ALREADY_AT_VENUE (the hedge went out before the crash); the venue record says it filled
    router = LookupHedgeRouter([{"status": "ALREADY_AT_VENUE"}])
    ex, rail, venue, router, _ = stage5(tmp_path, router=router)
    cloid = rail.cloid(option_order())
    router.records[f"{cloid}|hedge"] = {"status": "FILLED", "filled_qty": "0.4"}
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED", r
    assert router.lookups == [f"{cloid}|hedge"] and len(router.orders) == 1    # no take-back, no option unwind
    assert not rail.halted() and [s["reduce_only"] for s in venue.sends()] == [False]
    assert r.hedge.raw.get("resolved_by_lookup") is True


def test_stage5_hedge_unknown_without_a_position_read_takes_nothing_back(tmp_path):
    router = FakeHedgeRouter([RuntimeError("socket died"), {"status": "FILLED", "filled_qty": "0.4"}])
    ex, rail, venue, router, _ = stage5(tmp_path, router=router)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGE_FAILED_UNWIND_INCOMPLETE" and r.hedge_fill_known is False and rail.halted()
    assert "RECONCILE_REQUIRED" in r.reasons and "HEDGE_POSITION_UNREADABLE" in r.reasons
    assert len(router.orders) == 1                                            # no blind reduce-only take-back of the whole hedge
    unwind = venue.sends()[-1]                                                # the CONFIRMED option fill is still unwound
    assert unwind["reduce_only"] is True and D(unwind["amount"]) == D("1")


@pytest.mark.parametrize("venue_net,takeback", [(D("0.4"), None), (D("0.6"), D("0.200"))])
def test_stage5_hedge_unknown_takeback_never_strips_an_earlier_trades_hedge(tmp_path, venue_net, takeback):
    ex, rail, venue, router, _ = stage5(tmp_path)
    assert ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin()).status == "HEDGED"
    ex.hedge_position_reader = lambda symbol: venue_net if symbol == "BTC" else None   # BTC net long: earlier 0.4 (+ this trade)
    router.answers = [RuntimeError("socket died")]
    r = ex.execute_option_with_hedge(option_order(cycle="c2"), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGE_FAILED_UNWIND_INCOMPLETE" and "RECONCILE_REQUIRED" in r.reasons
    assert "HEDGE_TAKEBACK_CAPPED_BY_POSITION" in r.reasons
    backs = [o for o in router.orders if o.reduce_only]
    if takeback is None:
        assert backs == []                                                    # the 0.4 on the venue is the EARLIER trade's hedge
    else:
        assert len(backs) == 1 and backs[0].side == "SELL" and backs[0].qty == takeback and backs[0].risk_action == "HALT"


def test_stage5_hedge_timeout_or_resting_is_a_failure(tmp_path):
    clock = Clock()
    router = FakeHedgeRouter([{"status": "RESTING", "filled_qty": "0"}, {"status": "FILLED", "filled_qty": "0.4"}],
                             clock=clock, advance_ms=10_000)
    ex, rail, venue, router, _ = stage5(tmp_path, router=router, clock=clock)
    r = ex.execute_option_with_hedge(option_order(quote_recv_ms=NOW - 100), option_delta=D("-0.4"), hedge=hedge_spec(),
                                     margin=margin())
    assert r.status.startswith("HEDGE_FAILED") and r.hedge.status == "UNKNOWN" and rail.halted()


def test_stage5_partial_hedge_outside_tolerance_unwinds_partial_too(tmp_path):
    router = FakeHedgeRouter([{"status": "PARTIAL", "filled_qty": "0.1"}, {"status": "FILLED", "filled_qty": "0.1"}])
    ex, rail, venue, router, _ = stage5(tmp_path, router=router)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGE_FAILED_UNWOUND" and r.unhedged_delta_residual == D("-0.3")
    assert router.orders[1].qty == D("0.1") and router.orders[1].side == "SELL" and router.orders[1].reduce_only


def test_stage5_partial_hedge_inside_owner_tolerance_is_hedged(tmp_path):
    router = FakeHedgeRouter([{"status": "PARTIAL", "filled_qty": "0.39"}])
    ex, rail, *_ = stage5(tmp_path, router=router, max_unhedged_delta=D("0.02"))
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED" and "PARTIAL_WITHIN_TOLERANCE" in r.reasons and not rail.halted()


class RaisingDeribit(FakeDeribit):
    """Openings time out (the reply is lost, the venue keeps no record the lookup can find) while raise_openings is set."""

    raise_openings = True

    def send(self, payload):
        if not payload["reduce_only"] and self.raise_openings:
            self.calls.append(("send", dict(payload)))
            raise TimeoutError("venue timeout")
        return super().send(payload)


class PositionedDeribit(RaisingDeribit):
    """Also answers private/get_position (signed net size per instrument), like DeribitV2SignedTransport.position."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.positions: dict = {}

    def position(self, instrument_name):
        return {"instrument_name": instrument_name, "size": str(self.positions.get(instrument_name, D(0)))}


def test_stage5_option_fill_unknown_unwinds_only_what_the_venue_position_shows(tmp_path):
    venue = PositionedDeribit()
    venue.positions[drb.instrument_name(option_order().leg)] = D("1")      # the order landed; only the reply was lost
    ex, rail, venue, router, _ = stage5(tmp_path, venue=venue)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "OPTION_FILL_UNKNOWN_UNWIND_INCOMPLETE" and rail.halted() and router.orders == []
    assert "OPTION_UNWIND_CAPPED_BY_POSITION" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    assert venue.sends()[-1]["reduce_only"] is True and D(venue.sends()[-1]["amount"]) == D("1")
    assert [c for c in venue.calls if c[0] == "lookup"]                    # looked up by cloid before anything was decided


def test_stage5_option_fill_unknown_never_closes_an_earlier_hedged_trade(tmp_path):
    venue = PositionedDeribit()
    venue.raise_openings = False
    ex, rail, venue, router, _ = stage5(tmp_path, venue=venue)
    assert ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin()).status == "HEDGED"
    venue.positions[drb.instrument_name(option_order().leg)] = D("1")      # the earlier, hedged contract
    venue.raise_openings = True
    before = len(venue.sends())
    r = ex.execute_option_with_hedge(option_order(cycle="c2"), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "OPTION_FILL_UNKNOWN_UNWIND_INCOMPLETE" and rail.halted()
    assert [s for s in venue.sends()[before:] if s["reduce_only"]] == []    # a reduce-only SELL 1 would strip the earlier hedge
    assert len(ex.book()[0]) == 1 and len(router.orders) == 1


def test_stage5_option_fill_unknown_without_a_position_read_sends_nothing(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path, venue=RaisingDeribit())
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "OPTION_FILL_UNKNOWN_UNWIND_INCOMPLETE" and rail.halted() and router.orders == []
    assert "OPTION_POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    assert [s for s in venue.sends() if s["reduce_only"]] == [] and r.unwind == ()


@pytest.mark.parametrize("mg,reason", [
    (None, "MARGIN_MISSING"),
    ("stale", "MARGIN_STALE"),
    ("future", "MARGIN_CLOCK"),
    ("im", "IM_UTILIZATION_CAP"),
    ("mm", "MM_UTILIZATION_CAP"),
    ("float", "EQUITY_USD_INVALID"),
])
def test_stage5_live_portfolio_margin_freshness_and_caps(tmp_path, mg, reason):
    ex, rail, venue, router, _ = stage5(tmp_path)
    m = {None: None, "stale": margin(recv_ms=NOW - 60_000), "future": margin(recv_ms=NOW + 5_000),
         "im": margin(initial_margin_usd=D("60000")), "mm": margin(maintenance_margin_usd=D("40000")),
         "float": margin(equity_usd=100000.0)}[mg]
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=m)
    assert r.status == "REFUSED" and reason in r.reasons and venue.calls == []


def test_stage5_disarmed_by_default_and_rejects_bad_inputs(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path, armed=False)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "REFUSED" and any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons) and venue.calls == []
    ex2, *_ = stage5(tmp_path / "b")
    for kw, why in ((dict(option_delta=D("1.5")), "OPTION_DELTA_OUT_OF_RANGE"), (dict(option_delta=0.4), "OPTION_DELTA_INVALID")):
        r = ex2.execute_option_with_hedge(option_order(), hedge=hedge_spec(), margin=margin(), **kw)
        assert why in r.reasons
    r = ex2.execute_option_with_hedge(option_order(reduce_only=True), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert "OPENINGS_ONLY_USE_FLATTEN_ALL" in r.reasons
    r = ex2.execute_option_with_hedge(option_order(amount="5"), option_delta=D("1"), hedge=hedge_spec(), margin=margin())
    assert r.status == "OPTION_NOT_PLACED" and "PREMIUM_ABOVE_CAP" in r.reasons   # inside the hedge cap: the rail's own gates rule
    ex3, *_ = stage5(tmp_path / "c", max_hedge_qty=D("0.1"))
    r = ex3.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert "HEDGE_QTY_ABOVE_CAP" in r.reasons


def test_stage5_flatten_all_unwinds_options_and_hedges_even_disarmed_and_halted(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path)
    assert ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin()).status == "HEDGED"
    ex._env = {}                                                             # owner disarms
    rail._env = {}
    ex.halt()
    fr = ex.flatten_all("flat1")
    assert fr.errors == ()
    assert fr.options and fr.options[0].status == drb.ACCEPTED and fr.options[0].payload["reduce_only"] is True
    assert fr.options[0].payload["side"] == "SELL"
    pos, fill = fr.hedges[0]
    assert pos.side == "BUY" and fill.status == "FILLED"
    closer = router.orders[-1]
    assert closer.side == "SELL" and closer.reduce_only is True and closer.risk_action == "FLATTEN" and closer.qty == D("0.4")
    assert ex.book() == ((), ())


def test_stage5_flatten_all_survives_a_raising_hedge_router(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path)
    ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    router.answers = [RuntimeError("down")]
    fr = ex.flatten_all("flat2")
    assert fr.options[0].payload["reduce_only"] is True                     # options still unwound
    assert fr.hedges[0][1].status == "UNKNOWN" and len(ex.book()[1]) == 1   # hedge kept in the book for the next pass


def test_stage5_strict_mainnet_only_refuses_testnet_transport(tmp_path):
    rail = drb.DeribitOptionsRail(tmp_path / "d.json")
    testnet = DeribitV2SignedTransport(base_url=DERIBIT_TESTNET_URL, strict_mainnet_only=False)
    with pytest.raises(X.ExecutorConfigError):
        X.DeribitVolLiveExecutor(rail, testnet, FakeHedgeRouter())
    mainnet = DeribitV2SignedTransport()
    ex = X.DeribitVolLiveExecutor(rail, mainnet, FakeHedgeRouter())
    assert rail.transport is mainnet and not ex.armed()
    with pytest.raises(X.ExecutorConfigError):                              # the rail is already wired to another transport
        X.DeribitVolLiveExecutor(rail, FakeDeribit(), FakeHedgeRouter())


def test_stage5_hl_router_adapter_opening_needs_router_gates_reduction_does_not(tmp_path):
    class HLVenue:
        def __init__(self):
            self.submitted = []

        def lookup_order_by_cloid(self, venue, symbol, cloid):
            return None

        def submit(self, order):
            self.submitted.append(dict(order))
            return {"status": "filled", "filled_qty": str(order["qty"])}

        def cancel_by_cloid(self, venue, symbol, cloid):
            return {"status": "canceled"}

    pol = hl.StrategyPolicy("stage5_delta_hedge", "vol", frozenset({hl.VENUE_HL}), D("1000000"), D("2"), proof_gate_passed=True,
                            dsr=D("1.2"), pbo=D("0.2"), forward_record_verified=True)
    venue = HLVenue()
    router = hl.HLUniversalRouter({"stage5_delta_hedge": pol}, tmp_path / "hl.jsonl", universe={hl.VENUE_HL: ["BTC"]},
                                  transport=venue, armed=False, clock=Clock())
    adapter = X.HLRouterDeltaHedge(router)
    spec = hedge_spec()
    fill = X.read_hedge_answer(adapter(X.HedgeOrder("BTC", "BUY", D("0.4"), "n1|hedge", False, None, spec)))
    assert fill.status == "REJECTED" and venue.submitted == []              # disarmed router: an opening hedge is refused
    fill = X.read_hedge_answer(adapter(X.HedgeOrder("BTC", "SELL", D("0.4"), "n1|flat", True, "FLATTEN", spec)))
    assert fill.status == "FILLED" and fill.filled_qty == D("0.4")
    sent = venue.submitted[-1]
    assert sent.get("reduce_only") is True


def test_read_hedge_answer_never_reads_doubt_as_filled():
    assert X.read_hedge_answer(None).status == "UNKNOWN"
    assert X.read_hedge_answer({"status": "FILLED"}).status == "UNKNOWN"              # a fill without its size
    assert X.read_hedge_answer({"status": "ALREADY_AT_VENUE"}).status == "UNKNOWN"
    assert X.read_hedge_answer({"status": "RESTING", "filled_qty": "0"}).status == "UNKNOWN"
    assert X.read_hedge_answer({"status": "FILLED", "filled_qty": 0.4}).status == "UNKNOWN"  # float refused
    r = X.read_hedge_answer({"status": "REJECTED"})
    assert r.status == "REJECTED" and r.filled_qty == D(0) and r.known


# ===================================================================================================== Stage 6 fixtures
class FakeBinaryVenue:
    """A Polymarket / Kalshi double: fills `fill` of BUYs (rests the remainder), `sell_fill` of SELLs; cancel freezes the fill."""

    def __init__(self, name, fill=D(1), sell_fill=D(1), accept=True, raise_on_buy=False):
        self.name, self.fill, self.sell_fill, self.accept, self.raise_on_buy = name, fill, sell_fill, accept, raise_on_buy
        self.book: dict = {}
        self.calls: list = []

    def lookup(self, cloid):
        self.calls.append(("lookup", cloid))
        rec = self.book.get(cloid)
        return dict(rec) if rec else None

    def send(self, payload):
        self.calls.append(("send", dict(payload)))
        if payload["side"] == "BUY" and self.raise_on_buy:
            raise TimeoutError("venue timeout")
        if not self.accept and payload["side"] == "BUY":
            return {"accepted": False, "status": "VENUE_REJECTED"}
        size = D(payload["size"])
        frac = self.fill if payload["side"] == "BUY" else self.sell_fill
        filled = size * frac
        status = "filled" if frac >= 1 else "resting"
        rec = {"status": status, "filled_amount": str(filled), "side": payload["side"]}
        self.book[payload["cloid"]] = rec
        return {"accepted": True, **rec}

    def cancel(self, cloid):
        self.calls.append(("cancel", cloid))
        if cloid in self.book:
            self.book[cloid]["status"] = "canceled"
        return {"accepted": True}

    def sends(self):
        return [c[1] for c in self.calls if c[0] == "send"]


def leg(venue, outcome, price, depth, market=None, exit_price="0.01"):
    return X.ArbLeg(venue=venue, market_id=market or f"{venue}-MKT-1", outcome=outcome, limit_price=D(price), depth_shares=D(depth),
                    exit_price=D(exit_price), time_to_expiry_s=86_400)


def stage6(tmp_path, *, poly=None, kalshi=None, armed=True, **kw):
    clock = Clock()
    poly = poly or FakeBinaryVenue("polymarket")
    kalshi = kalshi or FakeBinaryVenue("kalshi")
    rail = pmx.PredictionMarketsRail(tmp_path / "pm.json", proof_gate_passed=True, env={"APEX_PREDICTION_LIVE_ARMED": "1"},
                                     now_ms=clock, min_edge_bp=D("100"), max_market_loss_usd=D("500"))
    ex = X.PredictionArbLiveExecutor(rail, poly, kalshi, env={X.STAGE6_ARM_ENV: "1", **FULL_MODE} if armed else {}, now_ms=clock, **kw)
    return ex, rail, poly, kalshi


def pair():
    return leg("polymarket", "YES", "0.40", "100"), leg("kalshi", "NO", "0.55", "50")


# ===================================================================================================== Stage 6 tests
def test_stage6_fees_are_exact():
    assert X.kalshi_fee_usd(D("0.55"), D("10")) == D("0.18")                 # ceil(0.07 x 10 x 0.55 x 0.45 = 0.17325)
    assert X.kalshi_fee_usd(D("0.50"), D("1")) == D("0.02")                  # ceil(0.0175)
    assert X.polymarket_fee(D("0.40"), D("10"), D("0")) == D("0")
    assert X.polymarket_fee(D("0.40"), D("3"), D("7")) == D("0.000840")
    assert X.polymarket_fee(D("0.33"), D("1"), D("1")) == D("0.000033")
    with pytest.raises(X.ExecutorInputError):
        X.kalshi_fee_usd(D("0.555"), D("10"))
    with pytest.raises(X.ExecutorInputError):
        X.kalshi_fee_usd(D("0.55"), D("1.5"))


def test_stage6_dutch_book_pair_hedged_thinner_leg_first(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path)
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-1")
    assert r.status == "PAIR_HEDGED", r
    assert r.plan.first.venue == "kalshi"                                    # depth 50 < 100: the thinner leg goes first
    assert r.plan.cost_usd == D("9.68") and r.plan.net_edge_usd == D("0.32")
    assert kalshi.sends()[0]["side"] == "BUY" and poly.sends()[0]["side"] == "BUY"
    assert poly.sends()[0]["size"] == D("10") and kalshi.sends()[0]["count"] == 10
    assert ex.total_notional() == D("9.68")
    # order of the two venue sends: Kalshi's journal INTENT comes before Polymarket's
    intents = [rec["data"]["payload"]["venue"] for rec in rail.journal.records() if rec["event"] == "INTENT"]
    assert intents == ["kalshi", "polymarket"]


def test_stage6_fee_kills_an_otherwise_positive_book_before_any_transport(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path)
    # 0.40 + 0.58 = 0.98 < 0.99 without fees, but Kalshi's ceil fee (0.18 on 10) makes 9.98 > 9.90
    r = ex.execute_dutch_book_pair(leg("polymarket", "YES", "0.40", "100"), leg("kalshi", "NO", "0.58", "50"), shares=D("10"),
                                   cycle=CYCLE, event_key="EVT-2")
    assert r.status == "REFUSED" and "ARB_EDGE_NOT_POSITIVE" in r.reasons
    assert poly.calls == [] and kalshi.calls == []
    r = ex.execute_dutch_book_pair(leg("polymarket", "YES", "0.40", "100"), leg("kalshi", "NO", "0.60", "50"), shares=D("10"),
                                   cycle=CYCLE, event_key="EVT-3")
    assert r.status == "REFUSED" and poly.calls == [] and kalshi.calls == []


@pytest.mark.parametrize("a,b,why", [
    (leg("polymarket", "YES", "0.40", "100"), leg("kalshi", "YES", "0.50", "50"), "LEGS_NOT_COMPLEMENTARY"),
    (leg("polymarket", "YES", "0.405", "100"), leg("kalshi", "NO", "0.50", "50"), "PRICE_OFF_TICK"),
    (leg("polymarket", "YES", "0.40", "100"), leg("kalshi", "NO", "1.00", "50"), "PRICE_OUT_OF_BOUNDS"),
    (leg("polymarket", "YES", "0.40", "0.5"), leg("kalshi", "NO", "0.50", "50"), "SIZE_BELOW_MIN_OR_DEPTH"),
    (leg("binance", "YES", "0.40", "100"), leg("kalshi", "NO", "0.50", "50"), "VENUE_NOT_ALLOWLISTED"),
])
def test_stage6_malformed_pairs_refused_before_any_transport(tmp_path, a, b, why):
    ex, rail, poly, kalshi = stage6(tmp_path)
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT")
    assert r.status == "REFUSED" and why in r.reasons and poly.calls == [] and kalshi.calls == []


def test_stage6_leg2_failure_exits_leg1_reduce_only(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, poly=FakeBinaryVenue("polymarket", accept=False))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-4")
    assert r.status == "PAIR_PARTIAL_SURPLUS_EXITED", r
    assert r.leg1_filled == D("10") and r.leg2_filled == D("0") and r.hedged_shares == D("0")
    exit_order = kalshi.sends()[-1]
    assert exit_order["side"] == "SELL" and exit_order["reduce_only"] is True and exit_order["count"] == 10
    assert not rail.halted() and ex.positions() == ()


def test_stage6_leg2_failure_with_unconfirmed_exit_latches_rail_halt(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, poly=FakeBinaryVenue("polymarket", accept=False),
                                    kalshi=FakeBinaryVenue("kalshi", sell_fill=D("0")))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-5")
    assert r.status == "RAIL_HALT" and r.rail_halted and rail.halted() and ex.halted()
    r2 = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle="c2", event_key="EVT-6")
    assert r2.status == "REFUSED" and "HALTED" in r2.reasons


def test_stage6_partial_leg1_scales_leg2_to_exact_filled_qty(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, kalshi=FakeBinaryVenue("kalshi", fill=D("0.6")))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-7")
    assert r.status == "PAIR_HEDGED" and "PAIR_SMALLER_THAN_PLAN" in r.reasons and r.exits == ()
    assert ("cancel", kalshi.sends()[0]["cloid"]) in kalshi.calls             # leg-1 remainder cancelled first
    assert r.leg1_filled == D("6") and poly.sends()[0]["size"] == D("6") and r.hedged_shares == D("6")
    assert ex.total_notional() == D("6") * D("0.40") + D("6") * D("0.55") + X.kalshi_fee_usd(D("0.55"), D("6"))


def test_stage6_partial_leg2_exits_leg1_surplus(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, poly=FakeBinaryVenue("polymarket", fill=D("0.5")))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-8")
    assert r.status == "PAIR_PARTIAL_SURPLUS_EXITED", r
    assert r.leg2_filled == D("5") and r.hedged_shares == D("5")
    ex1 = kalshi.sends()[-1]
    assert ex1["side"] == "SELL" and ex1["count"] == 5 and ex1["reduce_only"] is True


def held(table):
    """A position reader over {(venue, market_id, outcome): shares}."""
    return lambda venue, market_id, outcome: table.get((venue, market_id, outcome), D(0))


def test_stage6_leg1_unknown_halts_and_exits_what_the_venue_shows(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, kalshi=FakeBinaryVenue("kalshi", raise_on_buy=True),
                                    position_reader=held({("kalshi", "kalshi-MKT-1", "NO"): D("10")}))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-9")
    assert r.status == "LEG1_UNKNOWN_EXITED" and r.rail_halted and rail.halted() and poly.sends() == []
    assert "RECONCILE_REQUIRED" in r.reasons and "EXIT_CAPPED_BY_POSITION" in r.reasons
    assert kalshi.sends()[-1]["side"] == "SELL" and kalshi.sends()[-1]["reduce_only"] is True and kalshi.sends()[-1]["count"] == 10
    assert len([c for c in kalshi.calls if c[0] == "lookup"]) >= 2           # looked up twice by cloid before calling it unknown


def test_stage6_leg1_unknown_never_sells_an_earlier_hedged_pair(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path)
    a, b = pair()
    assert ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-A").status == "PAIR_HEDGED"
    kalshi.raise_on_buy = True
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle="c2", event_key="EVT-B")
    assert r.status == "RAIL_HALT" and rail.halted() and "POSITION_UNREADABLE" in r.reasons and "RECONCILE_REQUIRED" in r.reasons
    assert [s for s in kalshi.sends() if s["side"] == "SELL"] == [] and r.exits == ()
    # with a position read that shows only the earlier pair's 10 NO, the cap is 0: still nothing sold
    ex2, rail2, poly2, kalshi2 = stage6(tmp_path / "r", position_reader=held({("kalshi", "kalshi-MKT-1", "NO"): D("10")}))
    assert ex2.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-A").status == "PAIR_HEDGED"
    kalshi2.raise_on_buy = True
    r = ex2.execute_dutch_book_pair(a, b, shares=D("10"), cycle="c2", event_key="EVT-B")
    assert r.status == "LEG1_UNKNOWN_EXITED" and "EXIT_CAPPED_BY_POSITION" in r.reasons and r.exits == ()
    assert [s for s in kalshi2.sends() if s["side"] == "SELL"] == [] and len(ex2.positions()) == 2


def test_stage6_leg2_unknown_exits_leg1_fill_but_never_sells_leg2_blind(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, poly=FakeBinaryVenue("polymarket", raise_on_buy=True))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-L2")
    assert r.status == "RAIL_HALT" and r.leg1_filled == D("10") and rail.halted() and "RECONCILE_REQUIRED" in r.reasons
    assert kalshi.sends()[-1]["side"] == "SELL" and kalshi.sends()[-1]["count"] == 10   # leg 1's CONFIRMED fill is exited
    assert [s for s in poly.sends() if s["side"] == "SELL"] == []                       # leg 2 unknown and unreadable: no blind SELL


def test_stage6_notional_caps_and_disarmed(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path, max_market_notional_usd=D("5"))
    a, b = pair()
    r = ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT")
    assert "MARKET_NOTIONAL_CAP" in r.reasons and kalshi.calls == []
    ex2, _, poly2, kalshi2 = stage6(tmp_path / "t", max_total_notional_usd=D("9"))
    assert "TOTAL_NOTIONAL_CAP" in ex2.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT").reasons
    ex3, _, poly3, kalshi3 = stage6(tmp_path / "d", armed=False)
    r = ex3.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT")
    assert any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons) and kalshi3.calls == [] and poly3.calls == []


def test_stage6_settlement_pnl_is_exact_and_releases_notional(tmp_path):
    ex, rail, poly, kalshi = stage6(tmp_path)
    a, b = pair()
    assert ex.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-S").status == "PAIR_HEDGED"
    s1 = ex.settle_market("kalshi", "kalshi-MKT-1", "NO")
    s2 = ex.settle_market("polymarket", "polymarket-MKT-1", "NO")
    assert (s1.payout_usd, s1.pnl_usd) == (D("10"), D("10") - D("5.50") - D("0.18"))
    assert (s2.payout_usd, s2.pnl_usd) == (D("0"), D("-4.00"))
    assert ex.realized_pnl_usd == D("0.32") and ex.total_notional() == D("0") and ex.positions() == ()
    with pytest.raises(X.ExecutorInputError):
        ex.settle_market("kalshi", "kalshi-MKT-1", "MAYBE")


def test_stage6_strict_mainnet_only_and_rail_wiring(tmp_path):
    class Testnet(FakeBinaryVenue):
        strict_mainnet_only = False

    rail = pmx.PredictionMarketsRail(tmp_path / "p.json")
    with pytest.raises(X.ExecutorConfigError):
        X.PredictionArbLiveExecutor(rail, Testnet("polymarket"), FakeBinaryVenue("kalshi"))

    class WrongHost(FakeBinaryVenue):
        base_url = "https://demo-api.kalshi.co"

    with pytest.raises(X.ExecutorConfigError):
        X.PredictionArbLiveExecutor(rail, FakeBinaryVenue("polymarket"), WrongHost("kalshi"))
    p, k = FakeBinaryVenue("polymarket"), FakeBinaryVenue("kalshi")
    X.PredictionArbLiveExecutor(rail, p, k)
    assert isinstance(rail.transport, X.PredictionVenueRouter)
    with pytest.raises(X.ExecutorConfigError):
        X.PredictionArbLiveExecutor(rail, FakeBinaryVenue("polymarket"), k)


# ===================================================================================================== Stage 7 fixtures
FLASHBOTS = "https://relay.flashbots.net"
RPC_HOST = "rpc.evm-provider.example"
SENDER_KEY = "0x" + "12" * 32                                        # test-only key: I11 recovers the signer
SENDER = Account.from_key(SENDER_KEY).address.lower()
FB_SIG = "0x" + "34" * 20 + ":0x" + "56" * 65
POOL = "0x" + "a1" * 20
NPM = "0x" + "b2" * 20
TOKEN = "0x" + "c3" * 20
WINDOW = X.BundleWindow(target_block=20_000_000, min_timestamp=NOW // 1000, max_timestamp=NOW // 1000 + 120)


class FakeRelay:
    def __init__(self, balance_wei=10 ** 18):
        self.calls = []
        self.balance_wei = balance_wei
        self.fail: dict = {}                           # method -> how many more calls raise a network error

    def __call__(self, url, body, headers):
        req = json.loads(body.decode())
        self.calls.append(req["method"])
        m = req["method"]
        if self.fail.get(m, 0) > 0:
            self.fail[m] -= 1
            raise ConnectionError("rpc blip")
        if m == "eth_callBundle":
            n = len(req["params"][0]["txs"])
            res = {"results": [{"txHash": "0x" + "01" * 32, "gasUsed": 21000} for _ in range(n)], "totalGasUsed": 21000 * n,
                   "gasFees": "1000000000000000"}
        elif m == "eth_getBalance":
            res = hex(self.balance_wei)
        elif m == "eth_sendBundle":
            res = {"bundleHash": "0x" + "ef" * 32}
        else:
            res = None
        return 200, json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()


# W62 C1 (relay I9): a reduction bundle is proven from its signed bytes by the relay's built-in rules over the contracts the
# executor is configured with (reduction_targets); the owner's (to, selector) reduction_allowlist is only an optional extra
REDUCTION_TARGETS = {"pools": (POOL,), "position_managers": (NPM,), "tokens": (TOKEN,)}
REDUCTION_ALLOWLIST = ((POOL, "0x573ade81"), (POOL, "0x69328dec"), (TOKEN, X.SEL_APPROVE), (NPM, X.SEL_DECREASE_LIQUIDITY),
                       (NPM, X.SEL_COLLECT))


def make_relay(poster, armed=True, allow_network=True, reduction_allowlist=None, reduction_targets=REDUCTION_TARGETS):
    return relay_mod.EvmPrivateRelayTransport(chain="ethereum", relay_url=FLASHBOTS, balance_rpc_url=f"https://{RPC_HOST}/v1",
                                              sender_address=SENDER, min_gas_balance_wei=10 ** 17,
                                              balance_rpc_allowed_hosts=[RPC_HOST], auth_signer=lambda body: FB_SIG,
                                              env={"APEX_EVM_PRIVATE_RELAY_LIVE_ARMED": "1"} if armed else {},
                                              allow_network=allow_network, poster=poster, reduction_allowlist=reduction_allowlist,
                                              reduction_targets=reduction_targets)


def _word(v):
    return format(int(v, 16) if isinstance(v, str) else v, "064x")


def repay_data(amount=2500 * 10 ** 6, on_behalf=None, asset=None):
    """Aave v3 repay(asset, amount, rateMode=2, onBehalfOf): onBehalfOf is the signer for a proven reduction (relay I9)."""
    return "0x573ade81" + _word(asset or TOKEN) + _word(amount) + _word(2) + _word(on_behalf or SENDER)


def withdraw_data(amount=10 ** 8, to=None, asset=None):
    """Aave v3 withdraw(asset, amount, to): `to` is the signer for a proven reduction (relay I9)."""
    return "0x69328dec" + _word(asset or TOKEN) + _word(amount) + _word(to or SENDER)


class Signer:
    def __init__(self):
        self.signed = []

    def __call__(self, tx):
        self.signed.append(tx)
        raw = "0x" + Account.sign_transaction({
            "type": 2, "chainId": tx.chain_id, "to": to_checksum_address(tx.to), "data": tx.data, "value": tx.value_wei,
            "nonce": tx.nonce, "gas": tx.gas_limit, "maxFeePerGas": tx.max_fee_per_gas_wei,
            "maxPriorityFeePerGas": tx.max_priority_fee_per_gas_wei}, SENDER_KEY).raw_transaction.hex().removeprefix("0x")
        return {"raw_tx": raw, "tx_hash": "0x" + hashlib.sha256(raw.encode()).hexdigest()}


class Simulator:
    def __init__(self, mode="ok"):
        self.mode, self.requests = mode, []

    def __call__(self, req):
        self.requests.append(req)
        if self.mode == "raise":
            raise ConnectionError("rpc down")
        if self.mode == "fail":
            return {"ok": False, "bundle_id": req["bundle_id"], "tx_hashes": req["tx_hashes"], "error": "execution reverted"}
        if self.mode == "wrong_bundle":
            return {"ok": True, "bundle_id": "evm_bundle:" + "0" * 64, "tx_hashes": req["tx_hashes"], "error": None}
        if self.mode == "wrong_hash":
            return {"ok": True, "bundle_id": req["bundle_id"], "tx_hashes": ["0x" + "99" * 32] * len(req["tx_hashes"])}
        return {"ok": True, "bundle_id": req["bundle_id"], "tx_hashes": list(req["tx_hashes"]), "error": None}


class FakeChain:
    """Read-only chain state for the deleverage expiry probe: head block / time, the signer's confirmed nonce, receipts found."""

    def __init__(self, head=WINDOW.target_block, nonce=None, receipts=True):
        self.head, self.ts, self.nonce, self.receipts, self.found = head, NOW // 1000, nonce, receipts, set()
        self.requests, self.mode = [], "ok"

    def __call__(self, req):
        self.requests.append(req)
        if self.mode == "raise":
            raise ConnectionError("rpc down")
        if self.mode == "malformed":
            return {"head_block": str(self.head)}
        bind = {"chain_id": req["chain_id"], "address": req["address"], "read_block": self.head}
        if self.mode == "wrong_chain":
            bind["chain_id"] = req["chain_id"] + 1
        elif self.mode == "no_chain_id":
            del bind["chain_id"]
        elif self.mode == "wrong_address":
            bind["address"] = "0x" + "ab" * 20
        elif self.mode == "read_block_lags":                          # nonce / receipts read at an older block than the head
            bind["read_block"] = self.head - 3
        elif self.mode == "no_read_block":
            del bind["read_block"]
        if self.mode == "list_receipts":
            return {**bind, "head_block": self.head, "head_timestamp": self.ts, "nonce": self.nonce,
                    "receipts": list(req["tx_hashes"])}
        rec = {h: h in self.found for h in req["tx_hashes"]} if self.receipts else None
        return {**bind, "head_block": self.head, "head_timestamp": self.ts, "nonce": self.nonce, "receipts": rec}


def tx(data="0x617ba037" + "00" * 128, to=POOL, nonce=7, chain_id=1, **kw):
    base = dict(chain_id=chain_id, to=to, data=data, value_wei=0, nonce=nonce, gas_limit=300_000, max_fee_per_gas_wei=40 * 10 ** 9,
                max_priority_fee_per_gas_wei=2 * 10 ** 9)
    base.update(kw)
    return X.EvmTx(**base)


def approve(amount, nonce=6):
    return tx(data=X.SEL_APPROVE + "00" * 12 + POOL[2:] + format(amount, "064x"), to=TOKEN, nonce=nonce)


def stage7(tmp_path, *, armed=True, rail_armed=True, relay_armed=True, sim="ok", halt=False, allow_network=True, chain=None):
    clock = Clock()
    tmp_path.mkdir(parents=True, exist_ok=True)
    halt_path = tmp_path / "GLOBAL_HALT"
    if halt:
        halt_path.write_text("halt")
    rail = defi.DefiYieldClmmRail(tmp_path / "defi.json", env={"APEX_DEFI_CLMM_LIVE_ARMED": "1"} if rail_armed else {},
                                  halt_path=halt_path, max_action_notional_usd=D("100000"), clock_ms=clock)
    poster = FakeRelay()
    relay = make_relay(poster, armed=relay_armed, allow_network=allow_network)
    signer, simulator = Signer(), Simulator(sim)
    ex = X.DefiClmmYieldLiveExecutor(rail, relay, tx_signer=signer, eth_call_simulator=simulator,
                                     env={X.STAGE7_ARM_ENV: "1", **FULL_MODE} if armed else {}, clock_ms=clock, chain_probe=chain)
    return ex, rail, relay, poster, signer, simulator, clock


def supply_req(**kw):
    base = {"action": "SUPPLY", "protocol": "aave_v3", "contract": POOL, "intent_key": "supply-1", "amount_usd": "1000",
            "max_slippage_bp": "10", "deadline_s": "300", "telemetry_age_s": "5", "post_hf": "NO_DEBT"}
    base.update(kw)
    return base


# ===================================================================================================== Stage 7 tests
def test_stage7_opening_broadcasts_only_after_passing_eth_call_simulation(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.execute_open(supply_req(), [approve(10 ** 21), tx()], WINDOW)
    assert r.status == relay_mod.STATE_SENT, r
    assert r.transport_result["broadcast"] is True and len(r.bundle_id) == 64
    assert poster.calls == ["eth_callBundle", "eth_getBalance", "eth_sendBundle"]
    assert sim.requests[0]["bundle_id"] == r.bundle_id and len(sim.requests[0]["tx_hashes"]) == 2
    assert [t.nonce for t in signer.signed] == [6, 7]
    # lookup first: the same intent is never handed over twice
    r2 = ex.execute_open(supply_req(), [approve(10 ** 21), tx()], WINDOW)
    assert r2.status == "DUPLICATE_LOOKUP_REQUIRED" and poster.calls.count("eth_sendBundle") == 1


@pytest.mark.parametrize("mode,code", [("fail", "SIMULATION_NOT_OK"), ("raise", "SIMULATOR_RAISED_ConnectionError"),
                                       ("wrong_bundle", "SIMULATION_BUNDLE_ID_MISMATCH"),
                                       ("wrong_hash", "SIMULATION_TX_HASH_MISMATCH")])
def test_stage7_mandatory_eth_call_refusal_never_broadcasts(tmp_path, mode, code):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path, sim=mode)
    r = ex.execute_open(supply_req(), [tx()], WINDOW)
    assert r.status == "SIMULATION_REFUSED" and r.transport_result["code"] == code
    assert r.transport_result["broadcast"] is False and poster.calls == []
    assert relay.bundle_state(r.bundle_id) == relay_mod.STATE_CANCELLED


@pytest.mark.parametrize("amount", [2 ** 256 - 1, 2 ** 255, 2 ** 256 - 2])
def test_stage7_infinite_approval_hard_blocked_never_signed(tmp_path, amount):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.execute_open(supply_req(), [approve(amount), tx()], WINDOW)
    assert r.status == "REFUSED" and "INFINITE_APPROVAL_BLOCKED" in r.reasons
    assert signer.signed == [] and poster.calls == []
    # also inside a reduction: never signed
    r = ex.execute_reduction({"action": "REPAY", "protocol": "aave_v3", "contract": POOL, "intent_key": "rp-1",
                              "amount_usd": "500"}, [approve(amount), tx()], WINDOW)
    assert r.status == "REFUSED" and "INFINITE_APPROVAL_BLOCKED" in r.reasons and signer.signed == []
    assert X.calldata_problem(X.SEL_APPROVE + "00" * 12 + POOL[2:] + format(10 ** 21, "064x")) is None
    assert X.calldata_problem(X.SEL_APPROVE + "00") == "APPROVE_CALLDATA_MALFORMED"
    assert X.calldata_problem(X.SEL_INCREASE_ALLOWANCE + "00" * 12 + POOL[2:] + "f" * 64) == "INFINITE_APPROVAL_BLOCKED"


def test_stage7_non_mainnet_chain_ids_blocked(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    for cid, why in ((11155111, "NON_MAINNET_CHAIN_ID"), (5, "NON_MAINNET_CHAIN_ID"), (42161, "CHAIN_ID_NOT_RELAY_CHAIN")):
        r = ex.execute_open(supply_req(), [tx(chain_id=cid)], WINDOW)
        assert r.status == "REFUSED" and why in r.reasons
    assert signer.signed == [] and poster.calls == []

    class Sepolia:
        chain_id = 11155111

        def build_bundle(self, *a, **k): ...
        def simulate(self, *a, **k): ...
        def send(self, *a, **k): ...
        def cancel(self, *a, **k): ...
        def halt(self, *a, **k): ...

    rail2 = defi.DefiYieldClmmRail(tmp_path / "d2.json", halt_path=None)
    with pytest.raises(X.ExecutorConfigError):
        X.DefiClmmYieldLiveExecutor(rail2, Sepolia(), tx_signer=Signer(), eth_call_simulator=Simulator())


def test_stage7_disarmed_or_halted_refuses_openings(tmp_path):
    ex, *_ = stage7(tmp_path, armed=False)
    r = ex.execute_open(supply_req(), [tx()], WINDOW)
    assert r.status == "REFUSED" and any(x.startswith("EXECUTOR_DISARMED") for x in r.reasons)
    ex2, rail2, relay2, poster2, signer2, *_ = stage7(tmp_path / "h", halt=True)
    r = ex2.execute_open(supply_req(), [tx()], WINDOW)
    assert r.status == "REFUSED" and "HALTED" in r.reasons and signer2.signed == []
    ex3, rail3, relay3, poster3, signer3, *_ = stage7(tmp_path / "r", rail_armed=False)
    r = ex3.execute_open(supply_req(), [tx()], WINDOW)
    assert r.status == "REFUSED" and any(x.startswith("DISARMED:") for x in r.reasons) and poster3.calls == []


def deleverage_plan(**kw):
    base = dict(action="REPAY", amount_usd="2500", intent_key="hf-guard-1",
                txs=(approve(2500 * 10 ** 6, nonce=10), tx(data=repay_data(), nonce=11)), window=WINDOW)
    base.update(kw)
    return X.DeleveragePlan(**base)


def test_stage7_hf_emergency_deleverage_works_disarmed_and_halted(tmp_path):
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, rail_armed=False, relay_armed=False, halt=True)
    assert ex.halted() and not ex.armed() and not relay.armed
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW - 2_000)
    r = ex.check_and_deleverage(tele, deleverage_plan())
    assert "HF_BELOW_EMERGENCY_FLOOR" in r.triggered_by
    assert r.status == relay_mod.STATE_SENT, r
    assert poster.calls == ["eth_callBundle", "eth_getBalance", "eth_sendBundle"]
    assert r.decision.risk_reducing is True and "DISARMED_REDUCTION_NOT_BLOCKED" in r.decision.warnings
    assert "GLOBAL_HALT_ACTIVE_REDUCTION_NOT_BLOCKED" in r.decision.warnings
    assert relay.halted                                                      # the watchdog latched HALT on the relay too


def test_stage7_hf_watchdog_triggers_on_proximity_and_stale_telemetry_and_ignores_healthy(tmp_path):
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path)
    assert ex.check_and_deleverage(X.HealthTelemetry("aave_v3", POOL, D("1.80"), NOW - 1_000), deleverage_plan()).status == "NO_ACTION"
    assert poster.calls == [] and not ex.halted()
    assert ex.hf_triggers(X.HealthTelemetry("aave_v3", POOL, D("1.80"), NOW - 1_000, liquidation_proximity=True)) == \
        ["LIQUIDATION_PROXIMITY"]
    assert "HF_TELEMETRY_STALE" in ex.hf_triggers(X.HealthTelemetry("aave_v3", POOL, D("1.80"), NOW - 120_000))
    assert "HF_TELEMETRY_INVALID" in ex.hf_triggers(X.HealthTelemetry("aave_v3", POOL, 1.2, NOW))
    assert "HF_TELEMETRY_TIME_MISSING" in ex.hf_triggers(X.HealthTelemetry("aave_v3", POOL, D("1.8"), None))
    r = ex.check_and_deleverage(X.HealthTelemetry("aave_v3", POOL, D("1.80"), NOW - 120_000), deleverage_plan(action="DELEVERAGE"))
    assert r.status == relay_mod.STATE_SENT and ex.halted()
    # openings are now refused, reductions still go
    assert ex.execute_open(supply_req(intent_key="s-2"), [tx(nonce=20)], WINDOW).status == "REFUSED"


def test_stage7_deleverage_plan_with_forbidden_calldata_is_never_signed(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.check_and_deleverage(X.HealthTelemetry("aave_v3", POOL, D("1.1"), NOW),
                                deleverage_plan(txs=(approve(2 ** 256 - 1, nonce=10),)))
    assert r.status == "DELEVERAGE_PLAN_INVALID" and "INFINITE_APPROVAL_BLOCKED" in r.reasons and signer.signed == []
    assert ex.halted()                                                       # still latched: no new risk


def test_stage7_reduction_eth_call_failure_is_a_warning_not_a_block(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path, sim="fail", armed=False, relay_armed=False)
    r = ex.execute_reduction({"action": "REPAY", "protocol": "aave_v3", "contract": POOL, "intent_key": "wd-1",
                              "amount_usd": "100"}, [tx(data=repay_data())], WINDOW)
    assert r.status == relay_mod.STATE_SENT and any(w.startswith("ETH_CALL_SIMULATION_NOT_OK") for w in r.warnings)
    r = ex.execute_reduction({"action": "WITHDRAW", "protocol": "aave_v3", "contract": POOL, "intent_key": "wd-2",
                              "amount_usd": "100"}, [tx(data=withdraw_data(), nonce=31)], WINDOW)
    assert r.status == "REFUSED" and r.reasons == ("TX_NOT_A_REDUCTION:WITHDRAW_DEBT_UNPROVEN:NO_DEBT_READER",), r   # W66 R-209
    assert len(signer.signed) == 1                                           # only the repay was ever signed
    r = ex.execute_reduction({"action": "WITHDRAW", "protocol": "aave_v3", "contract": POOL, "amount_usd": "100"},
                             [tx(nonce=30)], WINDOW)
    assert r.status == "REFUSED" and "INTENT_KEY_INVALID" in r.reasons


def test_stage7_deleverage_retries_as_a_new_bundle_after_a_failure_before_broadcast(tmp_path):
    chain = FakeChain()
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, halt=True, chain=chain)
    poster.fail["eth_callBundle"] = 1                                        # one transient relay-simulation network error
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW - 2_000)
    r1 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r1.status == "RELAY_SIMULATION_FAILED" and r1.transport_result["broadcast"] is False
    assert r1.transport_result["target_block"] == WINDOW.target_block and "eth_sendBundle" not in poster.calls
    # the same plan again: the executor's journal says the attempt died before the wire, so a new target block is required
    r2 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r2.status == "DELEVERAGE_RETRY_NEEDS_NEW_TARGET_BLOCK" and poster.calls == ["eth_callBundle"]
    nxt = X.BundleWindow(WINDOW.target_block + 1, WINDOW.min_timestamp, WINDOW.max_timestamp)
    r3 = ex.check_and_deleverage(tele, deleverage_plan(window=nxt))
    assert r3.status == relay_mod.STATE_SENT, r3                             # never permanently blocked by one transient error
    assert r3.decision.intent["intent_key"] == "hf-guard-1.r1" and r3.decision.risk_reducing is True
    assert poster.calls.count("eth_sendBundle") == 1
    # once SENT, the next tick is lookup-first while the bundle's target block is still open: never a second broadcast
    nxt2 = X.BundleWindow(WINDOW.target_block + 2, WINDOW.min_timestamp, WINDOW.max_timestamp)
    r4 = ex.check_and_deleverage(tele, deleverage_plan(window=nxt2))
    assert r4.status == "DUPLICATE_LOOKUP_REQUIRED" and poster.calls.count("eth_sendBundle") == 1
    # W62 A-2: the chain moved EXPIRY_CONFIRMATIONS past r3's target block, no receipt and the signer nonce unspent ->
    # EXPIRED_NOT_INCLUDED, then a retry (.r2) with the SAME nonces: the emergency deleverage is never run only once
    chain.head, chain.nonce = WINDOW.target_block + 1 + X.EXPIRY_CONFIRMATIONS, 10
    nxt3 = X.BundleWindow(WINDOW.target_block + 3, WINDOW.min_timestamp, WINDOW.max_timestamp)
    r5 = ex.check_and_deleverage(tele, deleverage_plan(window=nxt3))
    assert r5.status == relay_mod.STATE_SENT, r5
    assert r5.decision.intent["intent_key"] == "hf-guard-1.r2" and poster.calls.count("eth_sendBundle") == 2
    expired = [e["payload"] for e in rail.journal.entries if e["kind"] == "RESULT"
               and e["payload"].get("status") == X.EXPIRED_NOT_INCLUDED]
    assert len(expired) == 1 and expired[0]["broadcast"] is False and expired[0]["target_block"] == WINDOW.target_block + 1
    assert expired[0]["nonces"] == [10, 11] and r5.transport_result["nonces"] == [10, 11]


def test_stage7_deleverage_retry_with_frozen_telemetry(tmp_path):
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False)
    poster.fail["eth_callBundle"] = 1
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), None)              # recv_ms frozen / missing: the watchdog fires
    assert ex.check_and_deleverage(tele, deleverage_plan()).status == "RELAY_SIMULATION_FAILED"
    assert ex.check_and_deleverage(tele, deleverage_plan()).status == "DELEVERAGE_RETRY_NEEDS_NEW_TARGET_BLOCK"
    nxt = X.BundleWindow(WINDOW.target_block + 1, WINDOW.min_timestamp, WINDOW.max_timestamp)
    r = ex.check_and_deleverage(tele, deleverage_plan(window=nxt))
    assert r.status == relay_mod.STATE_SENT and r.decision.intent["intent_key"] == "hf-guard-1.r1", r


@pytest.mark.parametrize("bad", ["not a valid key!", "", None, "bad/key"])
def test_w62_a2_deleverage_without_a_valid_intent_key_is_refused_never_keyed_per_block(tmp_path, bad):
    """S4: a key derived from the target block made a retry at block + 1 look like a brand-new deleverage (no lookup, probe or
    nonce pin), so attempt 0 at nonces 10/11 and a plan at 12/13 could both land."""
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, chain=FakeChain(nonce=10))
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), None)
    r1 = ex.check_and_deleverage(tele, deleverage_plan(intent_key=bad))
    assert r1.status == "DELEVERAGE_INTENT_KEY_REQUIRED" and r1.reasons == ("INTENT_KEY_INVALID",), r1
    assert "HF_TELEMETRY_TIME_MISSING" in r1.triggered_by and ex.halted()   # HALT still latched: no new risk
    other = (approve(2500 * 10 ** 6, nonce=12), tx(data=repay_data(), nonce=13))
    r2 = ex.check_and_deleverage(tele, deleverage_plan(intent_key=bad, txs=other, window=_blk(1)))
    assert r2.status == "DELEVERAGE_INTENT_KEY_REQUIRED"
    assert signer.signed == [] and "eth_sendBundle" not in poster.calls and "eth_callBundle" not in poster.calls


def test_stage7_deleverage_attempt_that_may_have_been_broadcast_is_never_resent(tmp_path):
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False)
    poster.fail["eth_sendBundle"] = 1                                        # the send left the process; the reply was lost
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    r1 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r1.status == relay_mod.STATE_SEND_UNCONFIRMED and r1.transport_result["broadcast"] == "UNKNOWN"
    nxt = X.BundleWindow(WINDOW.target_block + 1, WINDOW.min_timestamp, WINDOW.max_timestamp)
    r2 = ex.check_and_deleverage(tele, deleverage_plan(window=nxt))
    assert r2.status == "DUPLICATE_LOOKUP_REQUIRED" and poster.calls.count("eth_sendBundle") == 1
    # a crash between the write-ahead INTENT and its RESULT: also lookup first, nothing signed or sent
    ex2, rail2, relay2, poster2, signer2, *_ = stage7(tmp_path / "crash", armed=False)
    req = {"action": "REPAY", "protocol": "aave_v3", "contract": POOL, "amount_usd": "2500", "intent_key": "hf-guard-1"}
    rail2.journal.append_if_absent("INTENT", rail2.evaluate(req).cloid, {"crashed": True})
    r3 = ex2.check_and_deleverage(tele, deleverage_plan(window=nxt))
    assert r3.status == "DUPLICATE_LOOKUP_REQUIRED" and signer2.signed == [] and poster2.calls == []


def _expired_rows(rail):
    return [e["payload"] for e in rail.journal.entries if e["kind"] == "RESULT" and e["payload"].get("status") == X.EXPIRED_NOT_INCLUDED]


def _blk(n):
    return X.BundleWindow(WINDOW.target_block + n, WINDOW.min_timestamp, WINDOW.max_timestamp)


def test_w62_a2_expired_deleverage_retries_only_with_its_own_nonces_and_survives_restart(tmp_path):
    chain = FakeChain()
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, chain=chain)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    r1 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r1.status == relay_mod.STATE_SENT and r1.transport_result["nonces"] == [10, 11]
    assert r1.transport_result["max_timestamp"] == WINDOW.max_timestamp and len(r1.transport_result["tx_hashes"]) == 2
    chain.head, chain.nonce = WINDOW.target_block + X.EXPIRY_CONFIRMATIONS, 10   # confirmed past, nonce unspent, no receipts
    other_nonces = (approve(2500 * 10 ** 6, nonce=12), tx(data=repay_data(), nonce=13))
    r2 = ex.check_and_deleverage(tele, deleverage_plan(txs=other_nonces, window=_blk(2)))
    assert r2.status == "DELEVERAGE_RETRY_NONCE_MISMATCH" and r2.reasons == ("EXPIRED_ATTEMPT_NONCES:10,11",)
    assert len(signer.signed) == 2 and poster.calls.count("eth_sendBundle") == 1
    assert len(_expired_rows(rail)) == 1 and chain.requests[0]["address"] == SENDER.lower()
    r3 = ex.check_and_deleverage(tele, deleverage_plan())                 # same target block: the same (expired) bundle id
    assert r3.status == "DELEVERAGE_RETRY_NEEDS_NEW_TARGET_BLOCK"
    r4 = ex.check_and_deleverage(tele, deleverage_plan(window=_blk(2)))
    assert r4.status == relay_mod.STATE_SENT and r4.decision.intent["intent_key"] == "hf-guard-1.r1"
    assert len(_expired_rows(rail)) == 1                                  # the expiry is journalled once, not re-probed
    # crash + restart: the durable journal still pins the nonces and still expires the next broadcast attempt
    chain.head = WINDOW.target_block + 2 + X.EXPIRY_CONFIRMATIONS
    rail2 = defi.DefiYieldClmmRail(tmp_path / "defi.json", env={}, halt_path=tmp_path / "GLOBAL_HALT",
                                   max_action_notional_usd=D("100000"), clock_ms=clock)
    poster2, signer2 = FakeRelay(), Signer()
    ex2 = X.DefiClmmYieldLiveExecutor(rail2, make_relay(poster2, armed=False), tx_signer=signer2, eth_call_simulator=Simulator(),
                                      clock_ms=clock, chain_probe=chain)
    assert ex2.check_and_deleverage(tele, deleverage_plan(txs=other_nonces, window=_blk(4))).status == \
        "DELEVERAGE_RETRY_NONCE_MISMATCH"
    r5 = ex2.check_and_deleverage(tele, deleverage_plan(window=_blk(4)))
    assert r5.status == relay_mod.STATE_SENT and r5.decision.intent["intent_key"] == "hf-guard-1.r2"
    assert [t.nonce for t in signer2.signed] == [10, 11] and len(_expired_rows(rail2)) == 2


@pytest.mark.parametrize("case", ["no_probe", "window_open", "one_confirmation", "timestamp_past_only", "receipt_found",
                                  "nonce_spent_receipts_unknown", "nonce_spent_receipts_false", "nonce_inside_range_receipts_false",
                                  "nonce_missing_receipts_false", "nonce_not_int", "probe_raises", "probe_malformed",
                                  "receipts_malformed", "receipts_partial", "wrong_chain", "no_chain_id", "wrong_address",
                                  "read_block_lags", "no_read_block"])
def test_w62_a2_possibly_included_deleverage_is_never_expired_on_doubt(tmp_path, case):
    chain = FakeChain()
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, chain=None if case == "no_probe" else chain)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    r1 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r1.status == relay_mod.STATE_SENT
    chain.head, chain.nonce = WINDOW.target_block + 5, 10
    if case == "window_open":
        chain.head, chain.ts = WINDOW.target_block, WINDOW.max_timestamp
    elif case == "one_confirmation":                                      # one block past: a shallow reorg can still include it
        chain.head = WINDOW.target_block + X.EXPIRY_CONFIRMATIONS - 1
    elif case == "timestamp_past_only":                                   # max_timestamp passed, target block not confirmed past
        chain.head, chain.ts = WINDOW.target_block + 1, WINDOW.max_timestamp + 600
    elif case == "receipt_found":
        chain.found.add(r1.transport_result["tx_hashes"][1])              # one tx landed: positive evidence wins over the nonce
    elif case == "nonce_spent_receipts_unknown":
        chain.nonce, chain.receipts = 12, False
    elif case == "nonce_spent_receipts_false":                            # S1: landed (nonce 12) but the receipt index is unsynced
        chain.nonce = 12
    elif case == "nonce_inside_range_receipts_false":                     # S1b: tx@10 consumed, receipts answer False
        chain.nonce = 11
    elif case == "nonce_missing_receipts_false":                          # no nonce: receipts alone never prove absence
        chain.nonce = None
    elif case == "nonce_not_int":
        chain.nonce = "10"
    elif case == "probe_raises":
        chain.mode = "raise"
    elif case == "probe_malformed":
        chain.mode = "malformed"
    elif case == "receipts_malformed":                                    # receipts not a mapping: doubt, even with the window past
        chain.mode = "list_receipts"
    elif case == "receipts_partial":                                      # a hash the probe did not answer for
        real = chain.__call__

        def partial(req):
            ans = real(req)
            ans["receipts"].pop(req["tx_hashes"][0])
            return ans
        ex._chain_probe = partial
    else:                                                                 # unbound answers: other chain / account / read block
        chain.mode = case
    r2 = ex.check_and_deleverage(tele, deleverage_plan(window=_blk(6)))
    assert r2.status == "DUPLICATE_LOOKUP_REQUIRED", (case, r2)
    assert poster.calls.count("eth_sendBundle") == 1 and len(signer.signed) == 2 and _expired_rows(rail) == []


def test_w62_a2_at_most_one_deleverage_attempt_can_ever_land(tmp_path):
    chain = FakeChain(nonce=10)
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, halt=True, chain=chain)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    keys = []
    for i in range(5):
        r = ex.check_and_deleverage(tele, deleverage_plan(window=_blk(2 * i)))
        assert r.status == relay_mod.STATE_SENT, (i, r)
        keys.append(r.decision.intent["intent_key"])
        bump = (approve(2500 * 10 ** 6, nonce=20 + i), tx(data=repay_data(), nonce=21 + i))
        chain.head = WINDOW.target_block + 2 * i + X.EXPIRY_CONFIRMATIONS  # that bundle's block passed (confirmed) without it
        assert ex.check_and_deleverage(tele, deleverage_plan(txs=bump, window=_blk(2 * i + 1))).status == \
            "DELEVERAGE_RETRY_NONCE_MISMATCH"
    assert keys == ["hf-guard-1"] + [f"hf-guard-1.r{n}" for n in range(1, 5)]
    sent = [e["payload"] for e in rail.journal.entries if e["kind"] == "RESULT" and e["payload"].get("broadcast") is True]
    assert len(sent) == 5 and {tuple(p["nonces"]) for p in sent} == {(10, 11)}   # one nonce pair: at most one bundle can land
    assert {t.nonce for t in signer.signed} == {10, 11}
    # an INTENT with no RESULT (crash mid-send) carries no hashes: never expired, lookup first even with the chain far ahead
    ex3, rail3, relay3, poster3, signer3, *_ = stage7(tmp_path / "crash", armed=False, chain=chain)
    req = {"action": "REPAY", "protocol": "aave_v3", "contract": POOL, "amount_usd": "2500", "intent_key": "hf-guard-1"}
    rail3.journal.append_if_absent("INTENT", rail3.evaluate(req).cloid, {"crashed": True})
    chain.head = WINDOW.target_block + 100
    assert ex3.check_and_deleverage(tele, deleverage_plan(window=_blk(50))).status == "DUPLICATE_LOOKUP_REQUIRED"
    assert signer3.signed == [] and poster3.calls == []


def test_w62_a2_expired_retry_pins_nonce_to_and_selector_per_slot(tmp_path):
    """S3: the same nonce set with the calls swapped (or re-targeted) would let leaked raw txs of two attempts combine."""
    chain = FakeChain(nonce=10)
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, chain=chain)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    assert ex.check_and_deleverage(tele, deleverage_plan()).status == relay_mod.STATE_SENT
    chain.head = WINDOW.target_block + X.EXPIRY_CONFIRMATIONS
    swapped = (tx(data=repay_data(), nonce=10), approve(2500 * 10 ** 6, nonce=11))
    retarget = (approve(2500 * 10 ** 6, nonce=10), tx(data=repay_data(), nonce=11, to=TOKEN))
    for i, txs in enumerate((swapped, retarget)):
        r = ex.check_and_deleverage(tele, deleverage_plan(txs=txs, window=_blk(2 + i)))
        assert r.status == "DELEVERAGE_RETRY_NONCE_MISMATCH" and r.reasons == ("EXPIRED_ATTEMPT_NONCES:10,11",), (i, r)
    assert len(signer.signed) == 2 and poster.calls.count("eth_sendBundle") == 1
    assert _expired_rows(rail)[0]["slots"] == [[10, TOKEN.lower(), X.SEL_APPROVE], [11, POOL.lower(), "0x573ade81"]]
    # a different amount in the same slots is allowed (the repay can be re-sized), and lands only at nonces 10 / 11
    resized = (approve(2400 * 10 ** 6, nonce=10), tx(data=repay_data(amount=2400 * 10 ** 6), nonce=11))
    r = ex.check_and_deleverage(tele, deleverage_plan(txs=resized, amount_usd="2400", window=_blk(4)))
    assert r.status == relay_mod.STATE_SENT and r.decision.intent["intent_key"] == "hf-guard-1.r1", r
    assert [t.nonce for t in signer.signed] == [10, 11, 10, 11]


def test_w62_a2_attempt_with_several_possibly_broadcast_results_is_never_expired(tmp_path):
    """Only the attempt's last RESULT was probed: an earlier possibly-broadcast bundle (other hashes / nonces) went unchecked."""
    chain = FakeChain(nonce=10)
    ex, rail, relay, poster, signer, sim, clock = stage7(tmp_path, armed=False, chain=chain)
    tele = X.HealthTelemetry("aave_v3", POOL, D("1.21"), NOW)
    r1 = ex.check_and_deleverage(tele, deleverage_plan())
    assert r1.status == relay_mod.STATE_SENT
    cloid = r1.decision.cloid
    later = dict(r1.transport_result, nonces=[20, 21], slots=[[20, TOKEN.lower(), X.SEL_APPROVE], [21, POOL.lower(), "0x573ade81"]],
                 tx_hashes=["0x" + "a1" * 32, "0x" + "a2" * 32], broadcast="UNKNOWN")
    rail.journal.append("RESULT", cloid, later)
    chain.head = WINDOW.target_block + 5
    r2 = ex.check_and_deleverage(tele, deleverage_plan(window=_blk(6)))
    assert r2.status == "DUPLICATE_LOOKUP_REQUIRED", r2
    assert _expired_rows(rail) == [] and poster.calls.count("eth_sendBundle") == 1 and len(signer.signed) == 2


def test_w62_a2_chain_probe_must_be_callable(tmp_path):
    rail = defi.DefiYieldClmmRail(tmp_path / "d.json", halt_path=None)
    with pytest.raises(X.ExecutorConfigError):
        X.DefiClmmYieldLiveExecutor(rail, make_relay(FakeRelay()), tx_signer=Signer(), eth_call_simulator=Simulator(),
                                    chain_probe="rpc")


def clmm_position(**kw):
    base = dict(protocol="hyperswap_v3", contract=NPM, token_id=42, tick_lower=600, tick_upper=1020, tick_spacing=60,
                current_tick=1200, telemetry_recv_ms=NOW - 3_000)
    base.update(kw)
    return X.ClmmPosition(**base)


TOKEN1 = "0x" + "d4" * 20
FOREIGN = "0x" + "66" * 20


def abi_word(v):
    return format(v % 2 ** 256, "064x")                                     # two's complement for a negative int24


def clmm_calldata(sel, tail="", **kw):
    """NonfungiblePositionManager calldata for one rebalance step, valid for clmm_position() / rebalance_plan() unless overridden."""
    if sel == X.SEL_DECREASE_LIQUIDITY:
        f = dict(token_id=42, liquidity=10 ** 12, amount0_min=0, amount1_min=999 * 10 ** 15, deadline=NOW // 1000 + 120)
        keys = ("token_id", "liquidity", "amount0_min", "amount1_min", "deadline")
    elif sel == X.SEL_COLLECT:
        f = dict(token_id=42, recipient=SENDER, amount0_max=2 ** 128 - 1, amount1_max=2 ** 128 - 1)
        keys = ("token_id", "recipient", "amount0_max", "amount1_max")
    elif sel == X.SEL_MINT:
        f = dict(token0=TOKEN, token1=TOKEN1, fee=3000, tick_lower=1140, tick_upper=1260, amount0_desired=5 * 10 ** 17,
                 amount1_desired=5 * 10 ** 17, amount0_min=499 * 10 ** 15, amount1_min=499 * 10 ** 15, recipient=SENDER,
                 deadline=NOW // 1000 + 120)
        keys = ("token0", "token1", "fee", "tick_lower", "tick_upper", "amount0_desired", "amount1_desired", "amount0_min",
                "amount1_min", "recipient", "deadline")
    else:                                                                     # increaseLiquidity
        f = dict(token_id=42, a=1, b=1, c=0, d=0, deadline=NOW // 1000 + 120)
        keys = tuple(f)
    f.update(kw)
    vals = [int(f[k], 16) if isinstance(f[k], str) else f[k] for k in keys]
    return sel + "".join(abi_word(v) for v in vals) + tail


def rebalance_txs(order=(X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT, X.SEL_MINT), to=NPM, steps=None, value_wei=0):
    steps = steps or {}
    return tuple(tx(data=clmm_calldata(sel, **steps.get(sel, {})), to=to, nonce=40 + i, value_wei=value_wei)
                 for i, sel in enumerate(order))


def rebalance_plan(**kw):
    base = dict(new_tick_lower=1140, new_tick_upper=1260, amount_usd="5000", max_slippage_bp="20", deadline_unix_s=NOW // 1000 + 300,
                now_unix_s=NOW // 1000, uncollected_fees_usd="12.5", expected_fee_usd="30", expected_lvr_usd="8", gas_usd="4",
                hedge_verified=True, hedge_ref="hl:BTC:short:1", residual_delta_frac="0.01", intent_key="rebal-1",
                txs=rebalance_txs(), window=WINDOW, expected_amounts_out=(0, 10 ** 18))   # out of range above: all token1
    base.update(kw)
    return X.RebalancePlan(**base)


def test_stage7_clmm_out_of_range_rebalance_and_fee_harvest_is_one_atomic_bundle(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.rebalance_clmm_position(clmm_position(), rebalance_plan())
    assert r.status == relay_mod.STATE_SENT, r
    assert [t.data[:10] for t in signer.signed] == [X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT, X.SEL_MINT]
    assert len(sim.requests[0]["tx_hashes"]) == 3 and poster.calls[-1] == "eth_sendBundle"
    intent = r.decision.intent
    assert intent["action"] == "REBALANCE_RANGE" and intent["tick_lower"] == 1140 and intent["tick_upper"] == 1260
    assert D(intent["expected_net_ev_usd"]) == D("30.5")                    # 12.5 + 30 - 8 - 4, exact
    assert D(intent["telemetry_age_s"]) == D("3")


@pytest.mark.parametrize("pos_kw,plan_kw,why", [
    ({}, dict(new_tick_lower=1150), "TICK_NOT_ON_GRID"),
    ({}, dict(new_tick_lower=1260, new_tick_upper=1320), "NEW_RANGE_EXCLUDES_PRICE"),
    ({}, dict(max_slippage_bp="80"), "SLIPPAGE_ABOVE_CEILING"),
    ({}, dict(deadline_unix_s=NOW // 1000 - 1), "DEADLINE_NOT_FRESH"),
    ({}, dict(deadline_unix_s=NOW // 1000 + 7200), "DEADLINE_NOT_FRESH"),
    ({}, dict(now_unix_s=NOW // 1000 - 600, deadline_unix_s=NOW // 1000), "NOW_NOT_PC_CLOCK"),
    ({}, dict(hedge_verified=False), "PERP_HEDGE_NOT_VERIFIED"),
    ({}, dict(residual_delta_frac="0.2"), "PERP_HEDGE_RESIDUAL_TOO_LARGE"),
    ({}, dict(expected_fee_usd="0", uncollected_fees_usd="5", gas_usd="4", expected_lvr_usd="1"), "NET_OF_GAS_EV_NOT_POSITIVE"),
    ({}, dict(gas_usd=4.0), "GAS_USD_INVALID"),
    ({}, dict(txs=rebalance_txs(order=(X.SEL_COLLECT, X.SEL_DECREASE_LIQUIDITY, X.SEL_MINT))), "REBALANCE_STEP_ORDER_INVALID"),
    ({}, dict(txs=rebalance_txs(to=POOL)), "REBALANCE_TARGET_NOT_POSITION_MANAGER"),
    ({}, dict(txs=rebalance_txs()[:2]), "REBALANCE_NEEDS_3_STEPS"),
    (dict(telemetry_recv_ms=NOW - 60_000), {}, "TELEMETRY_STALE"),
    (dict(protocol="meteora_dlmm"), {}, "CLMM_PROTOCOL_NOT_EVM"),
])
def test_stage7_clmm_rebalance_gates(tmp_path, pos_kw, plan_kw, why):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.rebalance_clmm_position(clmm_position(**pos_kw), rebalance_plan(**plan_kw))
    assert r.status == "REFUSED" and why in r.reasons, r
    assert signer.signed == [] and poster.calls == []


DEC, COL, MINT = X.SEL_DECREASE_LIQUIDITY, X.SEL_COLLECT, X.SEL_MINT


@pytest.mark.parametrize("steps,plan_kw,why", [
    ({DEC: dict(amount0_min=0, amount1_min=0)}, {}, "DECREASE_AMOUNT_MIN_OUTSIDE_SLIPPAGE"),          # zero mins
    ({DEC: dict(amount1_min=990 * 10 ** 15)}, {}, "DECREASE_AMOUNT_MIN_OUTSIDE_SLIPPAGE"),            # 100 bp > 20 bp plan
    ({DEC: dict(deadline=2 ** 256 - 1)}, {}, "DECREASE_DEADLINE_OUTSIDE_PLAN"),                       # max deadline
    ({DEC: dict(deadline=NOW // 1000)}, {}, "DECREASE_DEADLINE_OUTSIDE_PLAN"),
    ({DEC: dict(token_id=43)}, {}, "DECREASE_TOKEN_ID_MISMATCH"),
    ({DEC: dict(liquidity=0)}, {}, "DECREASE_LIQUIDITY_INVALID"),
    ({COL: dict(recipient=FOREIGN)}, {}, "COLLECT_RECIPIENT_NOT_SIGNER"),                            # foreign recipient
    ({COL: dict(token_id=7)}, {}, "COLLECT_TOKEN_ID_MISMATCH"),
    ({COL: dict(amount1_max=10 ** 17)}, {}, "COLLECT_MAX_INVALID"),
    ({MINT: dict(recipient=FOREIGN)}, {}, "MINT_RECIPIENT_NOT_SIGNER"),
    ({MINT: dict(tick_lower=1080)}, {}, "MINT_TICKS_NOT_PLAN_RANGE"),
    ({MINT: dict(tick_upper=-1260)}, {}, "MINT_TICKS_NOT_PLAN_RANGE"),
    ({MINT: dict(amount0_min=0, amount1_min=0)}, {}, "MINT_AMOUNT_MIN_OUTSIDE_SLIPPAGE"),
    ({MINT: dict(amount0_min=6 * 10 ** 17)}, {}, "MINT_AMOUNT_MIN_OUTSIDE_SLIPPAGE"),                 # min above desired
    ({MINT: dict(deadline=2 ** 256 - 1)}, {}, "MINT_DEADLINE_OUTSIDE_PLAN"),
    ({MINT: dict(token0=TOKEN1, token1=TOKEN)}, {}, "MINT_POOL_INVALID"),
    ({MINT: dict(tail="00" * 32)}, {}, "REBALANCE_CALLDATA_MALFORMED"),                              # trailing bytes
    ({}, dict(expected_amounts_out=None), "EXPECTED_AMOUNTS_OUT_INVALID"),
    ({}, dict(expected_amounts_out=(0, 0)), "EXPECTED_AMOUNTS_OUT_INVALID"),
    ({}, dict(txs=rebalance_txs(value_wei=1)), "REBALANCE_TX_VALUE_NOT_ZERO"),
    ({}, dict(txs=rebalance_txs(order=(DEC, COL, X.SEL_INCREASE_LIQUIDITY))), "REBALANCE_INCREASE_LIQUIDITY_CANNOT_BIND_RANGE"),
])
def test_stage7_clmm_rebalance_calldata_is_bound_to_the_plan(tmp_path, steps, plan_kw, why):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    kw = dict(plan_kw)
    kw.setdefault("txs", rebalance_txs(steps=steps))
    r = ex.rebalance_clmm_position(clmm_position(), rebalance_plan(**kw))
    assert r.status == "REFUSED" and why in r.reasons, r
    assert signer.signed == [] and poster.calls == []


def test_stage7_clmm_rebalance_needs_a_known_signer_and_decodes_negative_ticks(tmp_path):
    ex, *_ = stage7(tmp_path)
    assert ex.signer_address == SENDER                                       # default: the relay's sender
    ex.signer_address = None
    reasons, _ = ex.rebalance_reasons(clmm_position(), rebalance_plan())
    assert "SIGNER_ADDRESS_UNKNOWN" in reasons
    with pytest.raises(X.ExecutorConfigError):
        stage7_rail = defi.DefiYieldClmmRail(tmp_path / "s2.json", halt_path=None)
        X.DefiClmmYieldLiveExecutor(stage7_rail, make_relay(FakeRelay()), tx_signer=Signer(), eth_call_simulator=Simulator(),
                                    signer_address="not-an-address")
    assert X.abi_int24(int(abi_word(-887220), 16)) == -887220 and X.abi_int24(int(abi_word(1260), 16)) == 1260
    assert X.abi_int24(2 ** 24) is None
    pos = clmm_position(tick_lower=-1020, tick_upper=-600, current_tick=-1200)
    steps = {MINT: dict(tick_lower=-1260, tick_upper=-1140)}
    ex2, rail2, relay2, poster2, signer2, *_ = stage7(tmp_path / "neg")
    r = ex2.rebalance_clmm_position(pos, rebalance_plan(new_tick_lower=-1260, new_tick_upper=-1140,
                                                         txs=rebalance_txs(steps=steps), expected_amounts_out=(10 ** 18, 0),
                                                         ))
    assert r.status == "REFUSED" and "DECREASE_AMOUNT_MIN_OUTSIDE_SLIPPAGE" in r.reasons   # mins were set for token1, not token0
    steps[DEC] = dict(amount0_min=999 * 10 ** 15, amount1_min=0)
    r = ex2.rebalance_clmm_position(pos, rebalance_plan(new_tick_lower=-1260, new_tick_upper=-1140, intent_key="rebal-neg",
                                                         txs=rebalance_txs(steps=steps), expected_amounts_out=(10 ** 18, 0)))
    assert r.status == relay_mod.STATE_SENT, r


def test_stage7_in_range_position_is_left_alone(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path)
    r = ex.rebalance_clmm_position(clmm_position(current_tick=900), rebalance_plan())
    assert r.status == "NO_ACTION" and "IN_RANGE_NO_REBALANCE" in r.reasons and signer.signed == []


def test_stage7_relay_dry_run_is_not_a_broadcast(tmp_path):
    ex, rail, relay, poster, signer, sim, _ = stage7(tmp_path, relay_armed=False)
    r = ex.execute_open(supply_req(), [tx()], WINDOW)
    assert r.status == "RELAY_SIMULATION_FAILED" and r.transport_result["broadcast"] is False and poster.calls == []


def test_stage7_tx_shape_checks(tmp_path):
    ex, *_ = stage7(tmp_path)
    probs = ex.tx_problems([tx(max_fee_per_gas_wei=10 ** 12), tx(nonce=7)], opening=True)
    assert "MAX_FEE_PER_GAS_ABOVE_CAP" in probs and "DUPLICATE_NONCE" in probs
    assert "PRIORITY_FEE_ABOVE_MAX_FEE" in ex.tx_problems([tx(max_priority_fee_per_gas_wei=10 ** 12)], opening=False)
    assert "TX_TO_INVALID" in ex.tx_problems([tx(to="0x" + "0" * 40)], opening=False)
    assert "TX_DATA_INVALID" in ex.tx_problems([tx(data="0x123")], opening=False)
    assert "GAS_LIMIT_INVALID" in ex.tx_problems([tx(gas_limit=100)], opening=False)
    assert ex.tx_problems([], opening=False) == ["TX_PLAN_MISSING"]


def test_stage7_halt_latches_rail_and_relay(tmp_path):
    ex, rail, relay, *_ = stage7(tmp_path)
    rec = ex.halt("drill")
    assert rec.status == "HALTED" and ex.halted() and rail.halted()[0] and relay.halted
