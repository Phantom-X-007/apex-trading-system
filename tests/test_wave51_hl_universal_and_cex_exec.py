"""Wave 51: the Hyperliquid universal rail and the Binance/Bybit/OKX rail (apex/live/hl_universal_router.py, cex_multi_venue_exec.py).

Every test runs offline against FakeVenue, a venue-client double: nothing here opens a connection, reads a key or touches state/.
Tests named test_p0_* / test_p1_* / test_p2_* pin the findings of the external review of PR #455, one test (or more) per finding."""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.compact import _try_lock, _unlock
from apex.live import cex_multi_venue_exec as cx
from apex.live import hl_universal_router as hl
from apex.live.cex_multi_venue_exec import CexMultiVenueExecutor, CexOrderIntent
from apex.live.hl_universal_router import (HLUniversalOrderIntent, HLUniversalRouter, MarginSnapshot, StrategyPolicy, derive_cloid,
                                           load_policies, price_bucket, verify_journal)

NOW = 1_800_000_000_000


class FakeVenue:
    """Remembers every call. Answers an entry "filled" in full and a stop "resting", unless `answer(order)` returns (or raises)
    otherwise. A cancel turns a resting order into a cancelled one, as a venue does."""

    def __init__(self, answer=None, lookup_error=False, delay=0.0):
        self.sent, self.cancels, self.known = [], [], {}
        self.answer, self.lookup_error, self.delay = answer, lookup_error, delay

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        if self.lookup_error:
            raise ConnectionError("venue unreachable")
        return self.known.get(cloid)

    def submit(self, order):
        self.sent.append(dict(order))
        if self.delay:
            time.sleep(self.delay)
        ans = self.answer(order) if self.answer else None
        if ans is None and order["kind"] == "stop_loss":
            ans = {"status": "resting", "filled_qty": "0"}
        elif ans is None:
            ans = {"status": "filled", "filled_qty": str(order["qty"])}
        self.known[order["cloid"]] = ans
        return ans

    def cancel_by_cloid(self, venue, symbol, cloid):
        self.cancels.append(cloid)
        k = self.known.get(cloid)
        if k is not None and str(k.get("status")) in ("resting", "open", "new", "partially_filled"):
            self.known[cloid] = {"status": "canceled", "filled_qty": k.get("filled_qty", "0")}
        return {"status": "canceled"}

    def orders(self, kind="order"):
        return [o for o in self.sent if o["kind"] == kind]


def policy(sid="trend_hl", venues=("hyperliquid",), proven=True, **kw):
    row = dict(strategy_id=sid, family="trend", venues=frozenset(venues), max_notional_usd=D("5000"), max_leverage=D("3"),
               exec_styles=frozenset({hl.TAKER_IOC, hl.MAKER_ALO}), proof_gate_passed=proven, dsr=D("0.95"), pbo=D("0.20"),
               forward_record_verified=proven)
    row.update(kw)
    return StrategyPolicy(**row)


ALL = ("hyperliquid", "binance", "bybit", "okx")
POLICIES = {"trend_hl": policy(), "carry_x": policy("carry_x", venues=ALL, family="carry")}


def hl_router(tmp_path, venue=None, armed=True, policies=None, env=None, name="hl.jsonl", clock=None, **kw):
    r = HLUniversalRouter(POLICIES if policies is None else policies, tmp_path / name,
                          universe={"hyperliquid": {"BTC", "ETH", "xyz:TSLA", "xyz:GOLD"}}, transport=venue, armed=armed,
                          env={} if env is None else env, clock=clock or (lambda: NOW), **kw)
    r.set_margin("hyperliquid", MarginSnapshot(D("10000"), D("1000"), NOW))
    return r


def cex_exec(tmp_path, venue=None, armed=True, policies=None, env=None, used=D("1000"), clock=None, **kw):
    e = CexMultiVenueExecutor(POLICIES if policies is None else policies, tmp_path / "cex.jsonl",
                              universe={"binance": {"BTCUSDT"}, "bybit": {"BTCUSDT"}, "okx": {"BTC-USDT-SWAP"}}, transport=venue,
                              armed=armed, env={} if env is None else env, clock=clock or (lambda: NOW), **kw)
    for v in ("binance", "bybit", "okx"):
        e.set_margin(v, MarginSnapshot(D("10000"), used, NOW))
    return e


def hl_open(**kw):
    row = dict(strategy_id="trend_hl", symbol="BTC", side="buy", qty=D("0.01"), price=D("100050"), nonce_bucket="2026-12-02T10",
               leverage=D("2"), stop_loss_trigger=D("90000"), bid=D("99990"), ask=D("100010"), quote_recv_ms=NOW - 200)
    row.update(kw)
    return HLUniversalOrderIntent(**row)


def cex_open(**kw):
    row = dict(venue="binance", strategy_id="carry_x", symbol="BTCUSDT", side="buy", qty=D("0.01"), price=D("100050"), nonce_bucket="n1",
               market_type="spot", stop_loss_trigger=D("80000"), bid=D("99990"), ask=D("100010"), quote_recv_ms=NOW - 200)
    row.update(kw)
    return CexOrderIntent(**row)


def hl_short(**kw):
    return hl_open(**{"strategy_id": "carry_x", "side": "sell", "price": D("99950"), "stop_loss_trigger": D("110000"),
                      "nonce_bucket": "n1", **kw})


def partial_entry(filled):
    """An answer that part-fills every opening and leaves stops and reductions to the default."""
    return lambda o: {"status": "partially_filled", "filled_qty": filled} if o["kind"] == "order" and not o["reduce_only"] else None


def rejects(pred):
    return lambda o: {"status": "rejected", "filled_qty": "0"} if pred(o) else None


def pair_rails(tmp_path, hv, cv, sub=""):
    d = tmp_path / sub if sub else tmp_path
    d.mkdir(exist_ok=True)
    h = hl_router(d, hv)
    return h, cex_exec(d, cv, hl_router=h)


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


# ------------------------------------------------------------------------------------------------ the dual gate
@pytest.mark.parametrize("env", [{}, {"APEX_HL_UNIVERSAL_LIVE_ARMED": "0"}, {"APEX_HL_UNIVERSAL_LIVE_ARMED": "true"},
                                 {"APEX_HL_UNIVERSAL_LIVE_ARMED": " 1"}, {"APEX_CEX_MULTI_VENUE_LIVE_ARMED": "1"}])
def test_hl_opening_blocked_when_disarmed_by_default(tmp_path, env):
    v = FakeVenue()
    r = hl_router(tmp_path, v, armed=None, env=env)
    res = r.execute(hl_open())
    assert (res.status, res.reasons, v.sent) == (hl.BLOCKED, ("DISARMED",), [])
    assert hl.LIVE_ORDER_CAPABLE is False and cx.LIVE_ORDER_CAPABLE is False


@pytest.mark.parametrize("env", [{}, {"APEX_CEX_MULTI_VENUE_LIVE_ARMED": "yes"}, {"APEX_HL_UNIVERSAL_LIVE_ARMED": "1"}])
def test_cex_opening_blocked_when_disarmed_by_default(tmp_path, env):
    v = FakeVenue()
    res = cex_exec(tmp_path, v, armed=None, env=env).execute(cex_open())
    assert (res.status, res.reasons, v.sent) == (hl.BLOCKED, ("DISARMED",), [])


def test_only_exact_env_one_arms_and_disarm_stops_openings(tmp_path):
    v = FakeVenue()
    r = hl_router(tmp_path, v, armed=None, env={"APEX_HL_UNIVERSAL_LIVE_ARMED": "1"})
    assert r.execute(hl_open()).status == hl.FILLED
    r.disarm()
    assert r.execute(hl_open(nonce_bucket="n2")).reasons == ("DISARMED",)
    e = cex_exec(tmp_path, FakeVenue(), armed=None, env={"APEX_CEX_MULTI_VENUE_LIVE_ARMED": "1"})
    assert e.execute(cex_open()).status == hl.FILLED


def test_default_transport_is_dry_run_even_when_armed_and_proven(tmp_path):
    for res in (hl_router(tmp_path).execute(hl_open()), cex_exec(tmp_path).execute(cex_open())):
        assert res.status == hl.DRY_RUN and not res.sent and res.stop_cloid == ""


@pytest.mark.parametrize("bad", [dict(proof_gate_passed=False), dict(forward_record_verified=False), dict(dsr=D("0.90")),
                                 dict(dsr=None), dict(pbo=D("0.51")), dict(pbo=None)])
def test_proof_gate_blocks_unproven_even_when_armed(tmp_path, bad):
    pols = {"trend_hl": policy(**bad), "carry_x": policy("carry_x", venues=ALL, **bad)}
    hv, cv = FakeVenue(), FakeVenue()
    assert hl_router(tmp_path, hv, policies=pols).execute(hl_open()).reasons == ("PROOF_GATE",)
    assert cex_exec(tmp_path, cv, policies=pols).execute(cex_open()).reasons == ("PROOF_GATE",)
    assert hv.sent == cv.sent == []


# ------------------------------------------------------------------------------------------------ reductions are never blocked
@pytest.mark.parametrize("how", [dict(reduce_only=True), dict(action=hl.HALT), dict(action=hl.FLATTEN), dict(action=hl.REDUCE)])
@pytest.mark.parametrize("rail", ["hl", "cex"])
def test_risk_reductions_always_go_even_disarmed_unproven_and_capped(tmp_path, how, rail):
    """Disarmed, no proof (strategy unknown), 1,000x over the notional cap, no stop, stale quote, venue margin past 80 %."""
    v = FakeVenue()
    over = dict(strategy_id="ghost", side="sell", qty=D("100"), price=D("99000"), stop_loss_trigger=None, quote_recv_ms=NOW - 3_600_000,
                leverage=D("50"), **how)
    if rail == "hl":
        r = hl_router(tmp_path, v, armed=False, policies={})
        r.set_margin("hyperliquid", MarginSnapshot(D("10000"), D("9900"), NOW))
        res = r.execute(hl_open(**over))
    else:
        res = cex_exec(tmp_path, v, armed=False, policies={}, used=D("9900")).execute(cex_open(**over))
    assert res.status == hl.FILLED and res.risk_reducing and res.reasons == ()
    (sent,) = v.sent
    assert sent["reduce_only"] is True and sent["tif"] == "Ioc" and sent["qty"] == D("100")


@pytest.mark.parametrize("bad", [dict(qty=D("NaN")), dict(qty=D("Infinity")), dict(qty=D("0")), dict(qty=D("-1")), dict(qty=0.5),
                                 dict(qty="abc"), dict(price=D("-Infinity")), dict(price=99000.0), dict(side="short"),
                                 dict(venue="kraken"), dict(venue=["hyperliquid"]), dict(action=["HALT"]), dict(nonce_bucket="")])
def test_reduction_still_needs_a_well_formed_order(tmp_path, bad):
    v = FakeVenue()
    res = hl_router(tmp_path, v, armed=False).execute(hl_open(reduce_only=True, **bad))
    assert res.status == hl.INVALID and res.cloid == "" and v.sent == []


# ------------------------------------------------------------------------------------------------ deterministic cloid, lookup first
def test_cloid_is_deterministic_and_fits_each_venue():
    kw = dict(market_type="perp", reduce_only=False)
    a = derive_cloid("hyperliquid", "s", "BTC", "buy", D("1.0"), price_bucket(D("100050")), "n", **kw)
    assert a == derive_cloid("hyperliquid", "s", "BTC", "buy", "1", price_bucket(D("100090")), "n", **kw)
    assert re.fullmatch(r"0x[0-9a-f]{32}", a)
    assert a != derive_cloid("hyperliquid", "s", "BTC", "buy", "1", "100000", "n2", **kw)
    assert a != derive_cloid("hyperliquid", "s", "BTC", "sell", "1", "100000", "n", **kw)
    for venue in ("binance", "bybit", "okx"):
        assert re.fullmatch(r"ax[0-9a-f]{30}", derive_cloid(venue, "s", "BTC-USDT-SWAP", "buy", "1", "100000", "n", **kw))
    assert price_bucket(D("0.0012345")) == "0.001234" and price_bucket(D("100050")) == "100000"


def test_lookup_first_never_resends_a_cloid(tmp_path):
    v = FakeVenue()
    first = hl_router(tmp_path, v).execute(hl_open())
    again = hl_router(tmp_path, v).execute(hl_open())                 # a restarted rail on the same journal
    assert first.status == hl.FILLED and again.status == hl.DUPLICATE_SUPPRESSED and again.cloid == first.cloid
    assert len(v.orders()) == 1
    known = FakeVenue()
    known.known[first.cloid] = {"status": "filled", "filled_qty": "0.01"}
    res = hl_router(tmp_path, known, name="other.jsonl").execute(hl_open())
    assert res.status == hl.ALREADY_AT_VENUE and known.sent == []


def test_lookup_down_blocks_openings_but_not_reductions(tmp_path):
    v = FakeVenue(lookup_error=True)
    r = hl_router(tmp_path, v)
    assert r.execute(hl_open()).reasons == ("LOOKUP_UNAVAILABLE:ConnectionError",)
    red = r.execute(hl_open(reduce_only=True, side="sell"))
    assert red.status == hl.FILLED and red.reasons == ("LOOKUP_UNAVAILABLE:ConnectionError",) and len(v.sent) == 1


def test_timeout_is_unknown_settled_by_lookup_and_never_resent(tmp_path):
    class TimeoutThenLookupError(FakeVenue):
        def submit(self, order):
            if order["kind"] == "order":
                self.sent.append(dict(order))
                raise TimeoutError("no answer")
            return super().submit(order)

        def lookup_order_by_cloid(self, venue, symbol, cloid):
            if self.sent and cloid == self.sent[0]["cloid"]:
                raise TimeoutError("lookup timed out")
            return super().lookup_order_by_cloid(venue, symbol, cloid)

    v = TimeoutThenLookupError()
    r = hl_router(tmp_path, v)
    res = r.execute(hl_open())
    assert res.status == hl.UNKNOWN and res.stop_cloid                    # lookup failed: may hold a position, so its stop went too
    assert r.execute(hl_open()).status == hl.DUPLICATE_SUPPRESSED
    assert len(v.orders()) == 1 and len(v.orders("stop_loss")) == 1


# ------------------------------------------------------------------------------------------------ fail closed
@pytest.mark.parametrize("change, reason", [
    (dict(stop_loss_trigger=None), "MISSING_STOP"), (dict(stop_loss_trigger=D("100100")), "BAD_STOP"),
    (dict(stop_loss_trigger=D("40000")), "BAD_STOP"), (dict(stop_loss_trigger=90000.0), "BAD_STOP"),
    (dict(price=D("NaN")), "NOT_FINITE_POSITIVE:price"), (dict(qty=D("Infinity")), "NOT_FINITE_POSITIVE:qty"),
    (dict(qty=0.01), "NOT_FINITE_POSITIVE:qty"), (dict(quote_recv_ms=NOW - 6_000), "STALE_QUOTE"),
    (dict(quote_recv_ms=NOW + 5_000), "FUTURE_QUOTE"), (dict(quote_recv_ms=None), "MISSING_TIME_QUOTE"),
    (dict(bid=D("100020")), "BAD_QUOTE"), (dict(ask=D("NaN")), "BAD_QUOTE"), (dict(symbol="SOL"), "UNKNOWN_SYMBOL"),
    (dict(symbol="abc:TSLA"), "HIP3_DEX_NOT_ALLOWED"), (dict(symbol="xyz:TS-LA"), "BAD_SYMBOL"),
    (dict(venue="binance"), "UNKNOWN_VENUE:'binance'"),
    (dict(qty=D("1")), "OVER_NOTIONAL_CAP"), (dict(leverage=D("5")), "OVER_LEVERAGE_CAP"), (dict(leverage=D("NaN")), "BAD_LEVERAGE"),
    (dict(price=D("102000"), stop_loss_trigger=D("95000")), "PRICE_BAND"),
    (dict(exec_style=hl.MAKER_ALO, price=D("100010")), "ALO_WOULD_CROSS"), (dict(strategy_id="ghost"), "UNKNOWN_STRATEGY"),
    (dict(market_type="spot"), "HL_RAIL_PERPS_ONLY"), (dict(exec_style="vwap"), "BAD_EXEC_STYLE"),
    (dict(exec_style=[hl.MAKER_ALO]), "BAD_EXEC_STYLE"), (dict(venue=["hyperliquid"]), "UNKNOWN_VENUE:['hyperliquid']"),
])
def test_hl_fails_closed(tmp_path, change, reason):
    v = FakeVenue()
    res = hl_router(tmp_path, v).execute(hl_open(**change))
    assert res.status in (hl.INVALID, hl.BLOCKED) and reason in res.reasons and v.sent == []


def test_hl_margin_read_missing_stale_or_nan_fails_closed(tmp_path):
    for snap, reason in ((None, "MARGIN_UNKNOWN"), (MarginSnapshot(D("NaN"), D("0"), NOW), "MARGIN_UNKNOWN"),
                         (MarginSnapshot(D("10000"), D("0"), NOW - 61_000), "STALE_MARGIN"),
                         (MarginSnapshot(D("10000"), D("7600"), NOW), "OVER_MARGIN_CAP")):
        r = hl_router(tmp_path, FakeVenue(), name=f"{reason}.jsonl")
        r._margin.clear()
        if snap is not None:
            r.set_margin("hyperliquid", snap)
        assert r.execute(hl_open()).reasons == (reason,)


def test_hip3_builder_markets_and_maker_alo(tmp_path):
    v = FakeVenue()
    r = hl_router(tmp_path, v)
    tsla = r.execute(hl_open(symbol="xyz:TSLA", price=D("250.1"), bid=D("250.0"), ask=D("250.2"), stop_loss_trigger=D("225"),
                             exec_style=hl.MAKER_ALO))
    gold = r.execute(hl_open(symbol="xyz:GOLD", side="sell", price=D("2650"), bid=D("2649"), ask=D("2651"), stop_loss_trigger=D("2900")))
    assert tsla.status == gold.status == hl.FILLED and re.fullmatch(r"0x[0-9a-f]{32}", tsla.cloid)
    assert [o["tif"] for o in v.orders()] == ["Alo", "Ioc"]


def test_opening_carries_an_exchange_side_stop(tmp_path):
    v = FakeVenue()
    res = hl_router(tmp_path, v).execute(hl_open())
    entry, stop = v.sent
    assert entry["reduce_only"] is False and entry["qty"] == D("0.01") and entry["price"] == D("100050")
    assert stop == {**stop, "kind": "stop_loss", "side": "sell", "reduce_only": True, "tpsl": "sl", "is_market": True,
                    "trigger": D("90000"), "qty": D("0.01"), "cloid": res.stop_cloid, "parent": res.cloid}


def test_refused_stop_unwinds_the_opening(tmp_path):
    v = FakeVenue(rejects(lambda o: o["kind"] == "stop_loss"))
    res = hl_router(tmp_path, v).execute(hl_open())
    assert res.status == hl.STOP_FAILED_UNWOUND and res.reasons == ("STOP_REJECTED",)
    (flat,) = res.unwind
    assert flat.status == hl.FILLED and flat.risk_reducing and flat.side == "sell" and flat.qty == D("0.01")
    assert [(o["kind"], o["reduce_only"]) for o in v.sent] == [("order", False), ("stop_loss", True), ("order", True)]


# ------------------------------------------------------------------------------------------------ CEX margin cap and spot rules
def test_cex_margin_cap_80pct_per_venue(tmp_path):
    t = [NOW]
    e = cex_exec(tmp_path, FakeVenue(), used=D("6999.5"), clock=lambda: t[0])  # 6999.5 + 1000.5 = 8000.0: exactly 80 % passes
    assert e.execute(cex_open()).status == hl.FILLED
    assert e.execute(cex_open(nonce_bucket="n2")).reasons == ("OVER_MARGIN_CAP",)   # the first order's margin is reserved
    t[0] += 10
    assert e.set_margin("binance", MarginSnapshot(D("10000"), D("7000.5"), t[0]))   # a read taken after it holds it
    assert e.execute(cex_open(nonce_bucket="n2")).reasons == ("OVER_MARGIN_CAP",)   # 8001 > 8000
    e.set_margin("binance", MarginSnapshot(D("10000"), D("9000"), t[0]))
    assert e.execute(cex_open(venue="bybit", nonce_bucket="n3")).status == hl.FILLED  # independent: binance's use is not bybit's
    (tmp_path / "s").mkdir()
    stale = cex_exec(tmp_path / "s", FakeVenue())
    stale._margin.clear()
    stale.set_margin("okx", MarginSnapshot(D("10000"), D("1000"), NOW - 61_000))
    assert stale.execute(cex_open(venue="okx", symbol="BTC-USDT-SWAP", market_type="perp")).reasons == ("STALE_MARGIN",)


def test_cex_margin_cap_can_be_tightened_never_loosened(tmp_path):
    with pytest.raises(ValueError):
        cex_exec(tmp_path, margin_max=D("0.85"))
    with pytest.raises(ValueError):
        cex_exec(tmp_path, margin_max=0.5)
    e = cex_exec(tmp_path, FakeVenue(), margin_max=D("0.5"), used=D("4500"))
    assert e.execute(cex_open()).reasons == ("OVER_MARGIN_CAP",)


@pytest.mark.parametrize("change, reason", [
    (dict(leverage=D("2")), "SPOT_LEVERAGE_NOT_1"), (dict(side="sell", stop_loss_trigger=D("120000")), "SPOT_SHORT_NOT_SUPPORTED"),
    (dict(market_type="option"), "BAD_MARKET_TYPE"), (dict(symbol="btcusdt"), "BAD_SYMBOL"),
    (dict(venue="hyperliquid"), "UNKNOWN_VENUE:'hyperliquid'"), (dict(stop_loss_trigger=None), "MISSING_STOP"),
    (dict(quote_recv_ms=NOW - 9_000), "STALE_QUOTE"),
])
def test_cex_fails_closed(tmp_path, change, reason):
    v = FakeVenue()
    res = cex_exec(tmp_path, v).execute(cex_open(**change))
    assert reason in res.reasons and v.sent == []


# ------------------------------------------------------------------------------------------------ paired legs
def test_pair_both_legs_fill(tmp_path):
    hv, cv = FakeVenue(), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.PAIRED_OK and res.compensation == ()
    assert [o["kind"] for o in hv.sent] == [o["kind"] for o in cv.sent] == ["order", "stop_loss"]


def test_pair_leg2_rejected_flattens_leg1_unblocked(tmp_path):
    hv, cv = FakeVenue(), FakeVenue(rejects(lambda o: o["kind"] == "order"))
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.LEG2_FAILED and "LEG2_REJECTED" in res.reasons
    (comp,) = res.compensation
    assert comp.status == hl.FILLED and comp.risk_reducing and comp.side == "buy" and comp.qty == D("0.01")
    assert hv.sent[-1]["reduce_only"] is True and hv.sent[-1]["side"] == "buy"
    assert res.leg1.stop_cloid in hv.cancels                               # flat again: its stop is taken off too


def test_pair_compensation_goes_even_after_both_rails_are_disarmed(tmp_path):
    rails = {}

    def answer(order):
        if order["kind"] == "order" and not order["reduce_only"]:
            rails["h"].disarm()
            rails["e"].disarm()
            return {"status": "rejected", "filled_qty": "0"}
    hv, cv = FakeVenue(), FakeVenue(answer)
    rails["h"], rails["e"] = pair_rails(tmp_path, hv, cv)
    res = rails["e"].execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.LEG2_FAILED and res.compensation[-1].status == hl.FILLED
    assert not rails["h"].owner_armed and hv.sent[-1]["reduce_only"] is True


def test_pair_leg2_unknown_unwinds_both_legs(tmp_path):
    def answer(order):
        if order["kind"] == "order" and not order["reduce_only"]:
            return {"status": "canceled"}                                 # terminal without filled_qty: exposure truly unknown
    hv, cv = FakeVenue(), FakeVenue(answer)
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.LEG2_FAILED and res.leg2.status == hl.UNKNOWN
    assert [(c.venue, c.side, c.risk_reducing) for c in res.compensation] == [("binance", "sell", True), ("hyperliquid", "buy", True)]
    assert res.leg2.cloid in cv.cancels and res.leg2.stop_cloid in cv.cancels


def test_pair_partial_fills_are_synced(tmp_path):
    hv, cv = FakeVenue(partial_entry("0.006")), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.PAIRED_OK and cv.orders()[0]["qty"] == D("0.006")       # leg 2 hedges what leg 1 filled
    hv2, cv2 = FakeVenue(), FakeVenue(partial_entry("0.004"))
    _, e2 = pair_rails(tmp_path, hv2, cv2, sub="b")
    res2 = e2.execute_paired_legs(hl_short(), cex_open())
    (trim,) = res2.compensation
    assert res2.status == cx.PAIRED_TRIMMED and trim.venue == "hyperliquid" and trim.qty == D("0.006") and trim.risk_reducing


def test_pair_leg1_rejected_sends_no_leg2(tmp_path):
    hv, cv = FakeVenue(rejects(lambda o: True)), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.LEG1_NOT_FILLED and res.leg2 is None and cv.sent == []


@pytest.mark.parametrize("leg1, leg2, reason", [
    (hl_short(), cex_open(stop_loss_trigger=None), "LEG2:MISSING_STOP"),
    (hl_short(), cex_open(strategy_id="trend_hl"), "LEG2:VENUE_NOT_ALLOWED"),
    (hl_short(quote_recv_ms=NOW - 60_000), cex_open(), "LEG1:STALE_QUOTE"),
    (hl_short(side="buy", stop_loss_trigger=D("90000"), price=D("100050")), cex_open(), "PAIR_NOT_OPPOSITE"),
    (hl_short(qty=D("0.02")), cex_open(), "PAIR_QTY_MISMATCH"), (hl_short(reduce_only=True), cex_open(), "PAIR_LEGS_MUST_OPEN"),
    (hl_short(exec_style=hl.MAKER_ALO, price=D("100020")), cex_open(), "PAIR_REQUIRES_TAKER_IOC"),
])
def test_pair_prevalidates_both_legs_before_sending(tmp_path, leg1, leg2, reason):
    hv, cv = FakeVenue(), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(leg1, leg2)
    assert res.status == hl.BLOCKED and reason in res.reasons and hv.sent == cv.sent == []


def test_pair_without_hl_rail_or_twice(tmp_path):
    hv, cv = FakeVenue(), FakeVenue()
    lone = CexMultiVenueExecutor(POLICIES, tmp_path / "lone.jsonl", transport=cv, armed=True, env={}, clock=lambda: NOW)
    assert "NO_RAIL_FOR_VENUE" in lone.execute_paired_legs(hl_short(), cex_open()).reasons
    _, e = pair_rails(tmp_path, hv, cv)
    assert e.execute_paired_legs(hl_short(), cex_open()).status == cx.PAIRED_OK
    assert e.execute_paired_legs(hl_short(), cex_open()).status == cx.PAIR_ALREADY_SENT
    assert len(hv.orders()) == len(cv.orders()) == 1


# ------------------------------------------------------------------------------------------------ the journal
def _keys(x):
    if isinstance(x, dict):
        return set(x) | set().union(*(_keys(v) for v in x.values()))
    return set().union(*(_keys(v) for v in x)) if isinstance(x, list) else set()


def test_journal_is_an_intact_hash_chain_with_no_secrets(tmp_path):
    r = hl_router(tmp_path, FakeVenue())
    r.execute(hl_open())
    r.execute(hl_open(stop_loss_trigger=None))
    lines = _lines(tmp_path / "hl.jsonl")
    assert verify_journal(tmp_path / "hl.jsonl") == [] and len(lines) >= 4
    assert [json.loads(ln)["kind"] for ln in lines][:3] == ["submit", "stop_submit", "result"]
    assert json.loads(lines[-1])["hash"] == r.journal.head
    keys = set().union(*(_keys(json.loads(ln)) for ln in lines))
    assert not [k for k in keys if any(w in k.lower() for w in hl.SECRET_WORDS)]
    for bad in ({"api_key": "x"}, {"signature": "0xab"}, {"px": 1.5}):
        with pytest.raises(ValueError):
            hl._clean(bad)


@pytest.mark.parametrize("tamper", ["edit", "delete", "swap"])
def test_tampered_journal_is_detected_and_holds_openings_not_reductions(tmp_path, tamper):
    path = tmp_path / "hl.jsonl"
    r = hl_router(tmp_path, FakeVenue())
    r.execute(hl_open())
    r.execute(hl_open(nonce_bucket="n2"))
    lines = _lines(path)
    if tamper == "edit":
        e = json.loads(lines[0])
        e["body"]["qty"] = "999"
        lines[0] = json.dumps(e, sort_keys=True, separators=(",", ":"))
    elif tamper == "delete":
        del lines[1]
    else:
        lines[0], lines[1] = lines[1], lines[0]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert verify_journal(path) != []
    v = FakeVenue()
    r2 = hl_router(tmp_path, v)
    assert r2.execute(hl_open(nonce_bucket="n3")).reasons == ("JOURNAL_CORRUPT",)
    red = r2.execute(hl_open(nonce_bucket="n3", reduce_only=True, side="sell"))
    assert red.status == hl.FILLED and red.reasons == ("JOURNAL_UNAVAILABLE:JournalError",)
    assert [o["reduce_only"] for o in v.sent] == [True]
    assert r.execute(hl_open(nonce_bucket="n4")).status == hl.BLOCKED     # the rail that wrote it sees the file changed under it


# ------------------------------------------------------------------------------------------------ policy rows
def test_policy_rows_are_strict():
    rows = [{"strategy_id": "a", "family": "trend", "venues": ["hyperliquid"], "max_notional_usd": "1000", "max_leverage": "2",
             "proof_gate_passed": True, "dsr": "0.95", "pbo": "0.1", "forward_record_verified": True}]
    assert load_policies(rows)["a"].proven
    for bad in ({"max_notional_usd": 1000.0}, {"max_leverage": "11"}, {"venues": ["kraken"]}, {"dsr": "NaN"},
                {"exec_styles": ["vwap"]}, {"strategy_id": "a b"}):
        with pytest.raises(ValueError):
            load_policies([{**rows[0], **bad}])
    with pytest.raises(ValueError):
        load_policies(rows * 2)
    assert not load_policies([{**rows[0], "proof_gate_passed": "true"}])["a"].proven


# ================================================================================================ review findings, PR #455
def test_p0_1_pair_never_mixes_dry_run_and_live_rails(tmp_path):
    hv = FakeVenue()
    e = cex_exec(tmp_path, None, hl_router=hl_router(tmp_path, hv))     # the CEX rail on the dry-run default, the HL rail live
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == hl.BLOCKED and "PAIR_TRANSPORT_MODE_MISMATCH" in res.reasons and hv.sent == []
    hv2, cv2 = FakeVenue(lambda o: {"status": "dry_run"}), FakeVenue()  # a live client that answers dry_run for leg 1
    _, e2 = pair_rails(tmp_path, hv2, cv2, sub="b")
    res2 = e2.execute_paired_legs(hl_short(), cex_open())
    assert res2.status == cx.PAIR_DRY_RUN and res2.leg2 is None and cv2.sent == []


def test_p0_2_a_fill_without_a_size_is_never_hedged_or_compared(tmp_path):
    assert hl._answer({"status": "partially_filled"}) == (hl.UNKNOWN, None)
    assert hl._answer({"status": "partially_filled", "filled_qty": "0"}) == (hl.UNKNOWN, None)
    assert hl._answer({"status": "filled", "filled_qty": "0"}) == (hl.UNKNOWN, None)
    assert hl._answer({"status": "partially_filled", "filled_qty": "0.4"}) == (hl.PARTIAL, D("0.4"))
    no_size = lambda o: {"status": "filled"} if o["kind"] == "order" and not o["reduce_only"] else None    # noqa: E731
    hv, cv = FakeVenue(no_size), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.LEG1_UNWOUND and res.leg2 is None and cv.sent == []
    assert res.compensation[0].risk_reducing and res.compensation[0].side == "buy"
    hv2, cv2 = FakeVenue(), FakeVenue(no_size)
    _, e2 = pair_rails(tmp_path, hv2, cv2, sub="b")
    res2 = e2.execute_paired_legs(hl_short(), cex_open())
    assert res2.status == cx.LEG2_FAILED and [c.venue for c in res2.compensation] == ["binance", "hyperliquid"]


def test_p0_3_an_automatic_unwind_never_fails_on_its_nonce(tmp_path):
    long = "n" * hl.MAX_NONCE
    v = FakeVenue(rejects(lambda o: o["kind"] == "stop_loss"))
    res = hl_router(tmp_path, v).execute(hl_open(nonce_bucket=long))
    assert res.status == hl.STOP_FAILED_UNWOUND and res.unwind[0].status == hl.FILLED
    child = hl.flatten_intent(hl_open(nonce_bucket=long), D("0.01"), "stopfail")
    assert child.nonce_bucket.startswith("h:") and len(child.nonce_bucket) <= hl.MAX_NONCE
    grandchild = hl.flatten_intent(child, D("0.01"), "pairfail")
    assert grandchild.nonce_bucket != child.nonce_bucket and len(grandchild.nonce_bucket) <= hl.MAX_NONCE


@pytest.mark.parametrize("raw", [b"\xff\xfe\x00garbage\n", b"[" * 100_000 + b"\n", b"\xc3\x28\n"],
                         ids=["not-utf8", "deep-nesting", "bad-utf8-sequence"])
def test_p0_4_a_corrupt_journal_never_crashes_the_rail_or_holds_a_halt(tmp_path, raw):
    (tmp_path / "hl.jsonl").write_bytes(raw)
    assert verify_journal(tmp_path / "hl.jsonl") != []
    v = FakeVenue()
    r = hl_router(tmp_path, v)                                          # opening it never raises
    res = r.execute(hl_open())
    assert res.status == hl.BLOCKED and "JOURNAL_CORRUPT" in res.reasons
    halt = r.execute(hl_open(action=hl.HALT, side="sell"))
    assert halt.status == hl.FILLED and v.sent[-1]["reduce_only"] is True


def test_p0_5_concurrent_openings_never_overrun_the_margin_cap(tmp_path):
    e = cex_exec(tmp_path, FakeVenue(delay=0.005), used=D("0"))
    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(lambda i: e.execute(cex_open(nonce_bucket=f"t{i}")), range(12)))
    filled = [r for r in results if r.status == hl.FILLED]
    assert len(filled) == 7                                             # 7 x 1000.5 = 7003.5 fits 8000; an 8th would not
    assert all(r.reasons == ("OVER_MARGIN_CAP",) for r in results if r.status != hl.FILLED)
    assert verify_journal(tmp_path / "cex.jsonl") == []


def test_p0_5_set_margin_ignores_older_reads_and_keeps_newer_reservations(tmp_path):
    t = [NOW + 10]
    e = cex_exec(tmp_path, FakeVenue(), used=D("6000"), clock=lambda: t[0])
    assert e.execute(cex_open()).status == hl.FILLED                    # 1000.5 reserved at NOW + 10
    assert not e.set_margin("binance", MarginSnapshot(D("10000"), D("0"), NOW - 5))     # older than the read held: ignored
    assert e.set_margin("binance", MarginSnapshot(D("10000"), D("6000"), NOW + 5))      # newer, but taken before the order
    assert e.execute(cex_open(nonce_bucket="n2")).reasons == ("OVER_MARGIN_CAP",)        # 6000 + 1000.5 + 1000.5 > 8000
    t[0] = NOW + 20
    assert e.set_margin("binance", MarginSnapshot(D("10000"), D("6500.5"), NOW + 11))   # taken after it: the reservation goes
    assert e.execute(cex_open(nonce_bucket="n2")).status == hl.FILLED


def test_p0_5_two_writers_share_one_journal_without_breaking_the_chain(tmp_path):
    p = tmp_path / "j.jsonl"
    a, b = hl.HashChainJournal(p, lambda: NOW), hl.HashChainJournal(p, lambda: NOW)
    assert [a.append("x", {"i": 1}), b.append("x", {"i": 2}), a.append("x", {"i": 3})] == [1, 2, 3]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: (a if i % 2 else b).append("x", {"i": i}), range(16)))
    assert verify_journal(p) == [] and len(_lines(p)) == 19


def test_p0_5_journal_held_by_another_writer_holds_openings_not_reductions(tmp_path, monkeypatch):
    v = FakeVenue()
    r = hl_router(tmp_path, v)
    monkeypatch.setattr(hl.HashChainJournal, "LOCK_WAIT_S", 0.05)
    fd = os.open(str(tmp_path / "hl.jsonl.lock"), os.O_RDWR | os.O_CREAT)
    try:
        _try_lock(fd)
        assert r.execute(hl_open()).reasons == ("JOURNAL_UNAVAILABLE:JournalError",)
        red = r.execute(hl_open(reduce_only=True, side="sell"))
        assert red.status == hl.FILLED and [o["reduce_only"] for o in v.sent] == [True]
    finally:
        _unlock(fd)
        os.close(fd)
    assert r.execute(hl_open()).status == hl.FILLED                     # nothing was reserved or claimed by the held attempt


class LateStopVenue(FakeVenue):
    """The stop's submit and immediate lookup time out; asked again after the cancel (which is lost), the stop is resting."""
    late = None

    def submit(self, order):
        if order["kind"] == "stop_loss":
            self.sent.append(dict(order))
            self.late = order["cloid"]
            raise TimeoutError("no answer")
        return super().submit(order)

    def lookup_order_by_cloid(self, venue, symbol, cloid):
        if cloid == self.late and cloid not in self.known:
            raise TimeoutError("lookup timed out")
        return super().lookup_order_by_cloid(venue, symbol, cloid)

    def cancel_by_cloid(self, venue, symbol, cloid):
        if cloid != self.late:
            return super().cancel_by_cloid(venue, symbol, cloid)
        self.cancels.append(cloid)
        self.known[cloid] = {"status": "resting", "filled_qty": "0"}
        raise ConnectionError("cancel lost")


def test_p1_1_an_unconfirmed_cancel_or_flatten_is_reported_not_claimed_unwound(tmp_path):
    res = hl_router(tmp_path, LateStopVenue()).execute(hl_open())
    assert res.status == hl.STOP_FAILED_UNWIND_INCOMPLETE
    assert "STOP_UNKNOWN" in res.reasons and "CANCEL_FAILED:stop" in res.reasons
    assert res.unwind[0].status == hl.FILLED and res.unwind[0].risk_reducing
    v = FakeVenue(rejects(lambda o: o["reduce_only"]))                  # the stop and the flatten are both refused
    res2 = hl_router(tmp_path, v, name="b.jsonl").execute(hl_open())
    assert res2.status == hl.STOP_FAILED_UNWIND_INCOMPLETE and "FLATTEN_INCOMPLETE:REJECTED" in res2.reasons


def test_p1_1_unwind_cancels_the_stop_once_flat(tmp_path):
    v = FakeVenue(lambda o: {"status": "resting", "filled_qty": "0"} if o["kind"] == "order" and not o["reduce_only"] else None)
    r = hl_router(tmp_path, v)
    it = hl_open(exec_style=hl.MAKER_ALO, price=D("99995"))
    res = r.execute(it)
    assert res.status == hl.RESTING and res.stop_cloid
    assert r.unwind(it, res) == ((), ()) and v.cancels == [res.cloid, res.stop_cloid]


def test_p1_2_ioc_partial_stop_is_sized_to_the_fill_and_never_resent(tmp_path):
    v = FakeVenue(partial_entry("0.004"))
    assert hl_router(tmp_path, v).execute(hl_open()).status == hl.PARTIAL
    assert v.orders("stop_loss")[0]["qty"] == D("0.004")
    m = FakeVenue(lambda o: {"status": "resting", "filled_qty": "0"} if o["kind"] == "order" else None)
    hl_router(tmp_path, m, name="m.jsonl").execute(hl_open(exec_style=hl.MAKER_ALO, price=D("99995")))
    assert m.orders("stop_loss")[0]["qty"] == D("0.01")                 # a resting maker order may still fill in full
    k = FakeVenue()
    r = hl_router(tmp_path, k, name="k.jsonl")
    it = hl_open(nonce_bucket="k")
    k.known[hl.child_cloid("hyperliquid", r._check(it)[0], "sl")] = {"status": "resting", "filled_qty": "0"}
    res = r.execute(it)
    assert res.status == hl.FILLED and res.stop_cloid and k.orders("stop_loss") == []     # held by the venue: read back, not resent


def test_p1_3_spot_perp_and_open_reduce_ids_never_collide(tmp_path):
    args = ("binance", "s", "BTCUSDT", "sell", "1", "100000", "n")
    assert len({derive_cloid(*args, market_type=m, reduce_only=r) for m in ("spot", "perp") for r in (False, True)}) == 4
    v = FakeVenue()
    e = cex_exec(tmp_path, v)
    short = cex_open(market_type="perp", side="sell", price=D("99950"), stop_loss_trigger=D("110000"))
    assert e.execute(short).status == hl.FILLED
    flat = e.execute(cex_open(side="sell", price=D("99950"), action=hl.FLATTEN))      # the spot leg: same decision, same numbers
    assert flat.status == hl.FILLED and flat.cloid != e._check(short)[0]


def test_p1_4_corrupt_leg2_journal_blocks_the_pair_before_leg1(tmp_path):
    (tmp_path / "cex.jsonl").write_bytes(b"not a journal\n")
    hv, cv = FakeVenue(), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == hl.BLOCKED and "LEG2:JOURNAL_CORRUPT" in res.reasons and hv.sent == cv.sent == []


def test_p1_4_two_legs_on_one_venue_must_fit_its_margin_together(tmp_path):
    v = FakeVenue()
    e = cex_exec(tmp_path, v, used=D("6500"))
    spot, perp = cex_open(), cex_open(market_type="perp", side="sell", price=D("100050"), stop_loss_trigger=D("110000"))
    assert e.precheck(spot) == () and e.precheck(perp) == ()            # each fits alone: 7500.5
    res = e.execute_paired_legs(spot, perp)
    assert res.status == hl.BLOCKED and "PAIR:OVER_MARGIN_CAP" in res.reasons and v.sent == []


def test_p1_4_a_leg2_cloid_already_sent_blocks_before_leg1(tmp_path):
    hv, cv = FakeVenue(), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    assert e.execute(cex_open()).status == hl.FILLED
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == hl.BLOCKED and "LEG2_CLOID_ALREADY_SENT" in res.reasons and hv.sent == []


def test_p1_4_leg2_already_at_the_venue_takes_both_legs_back(tmp_path):
    hv, cv = FakeVenue(), FakeVenue()
    _, e = pair_rails(tmp_path, hv, cv)
    cv.known[e._check(cex_open())[0]] = {"status": "filled", "filled_qty": "0.01"}
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.leg2.status == hl.ALREADY_AT_VENUE and res.status == cx.LEG2_FAILED
    assert [(c.venue, c.side, c.risk_reducing) for c in res.compensation] == [("binance", "sell", True), ("hyperliquid", "buy", True)]


def test_p1_4_a_trim_the_venue_refuses_is_reported_incomplete(tmp_path):
    hv, cv = FakeVenue(rejects(lambda o: o["kind"] == "order" and o["reduce_only"])), FakeVenue(partial_entry("0.004"))
    _, e = pair_rails(tmp_path, hv, cv)
    res = e.execute_paired_legs(hl_short(), cex_open())
    assert res.status == cx.PAIR_TRIM_INCOMPLETE and res.compensation[0].status == hl.REJECTED and "TRIM_REJECTED" in res.reasons


def _canon_line(e):
    return json.dumps(e, sort_keys=True, separators=(",", ":"))


def _rehash(e):
    e["hash"] = hl._entry_hash(e)
    return e


@pytest.mark.parametrize("damage, problem", [
    (lambda ls: [ls[0][:-1] + ',"seq":1}'] + ls[1:], "not strict"),                                        # duplicate key
    (lambda ls: [re.sub(r'"t_ms":\d+', '"t_ms":NaN', ls[0])] + ls[1:], "not strict"),                     # a NaN constant
    (lambda ls: [_canon_line(_rehash({**json.loads(ls[0]), "extra": 1}))] + ls[1:], "not a journal entry"),
    (lambda ls: [json.dumps(json.loads(ls[0]), sort_keys=True)] + ls[1:], "form does not match"),          # not canonical
])
def test_p1_5_only_canonical_strict_lines_verify(tmp_path, damage, problem):
    r = hl_router(tmp_path, FakeVenue())
    r.execute(hl_open())
    p = tmp_path / "hl.jsonl"
    p.write_text("\n".join(damage(_lines(p))) + "\n", encoding="utf-8")
    assert problem in verify_journal(p)[0]


def test_p1_5_empty_torn_or_symlinked_journals_fail(tmp_path, monkeypatch):
    r = hl_router(tmp_path, FakeVenue())
    r.execute(hl_open())
    p = tmp_path / "hl.jsonl"
    p.write_bytes(p.read_bytes()[:-1])
    assert verify_journal(p) == ["missing trailing newline (torn write)"]
    p.write_bytes(b"")
    assert verify_journal(p) == ["empty journal file"]
    assert "JOURNAL_CORRUPT" in hl_router(tmp_path, FakeVenue()).execute(hl_open(nonce_bucket="e")).reasons
    link = tmp_path / "link.jsonl"
    try:
        os.symlink(p, link)
        assert verify_journal(link) == ["journal path is a symlink"]
    except (OSError, NotImplementedError):
        pass                                                            # Windows without the symlink right: the check below still runs
    with monkeypatch.context() as m:
        m.setattr(Path, "is_symlink", lambda self: self.name in ("fake_link.jsonl", "linked_dir"))
        assert verify_journal(tmp_path / "fake_link.jsonl") == ["journal path is a symlink"]
        assert verify_journal(tmp_path / "linked_dir" / "j.jsonl") == ["journal path is a symlink"]


def test_p1_5_a_damaged_tail_keeps_deduplicating_reductions(tmp_path):
    v = FakeVenue()
    r = hl_router(tmp_path, v)
    red = hl_open(reduce_only=True, side="sell")
    assert r.execute(red).status == hl.FILLED                           # journal: submit, result
    p = tmp_path / "hl.jsonl"
    p.write_bytes(p.read_bytes()[:-1] + b"x\n")                         # its last line is damaged
    r2 = hl_router(tmp_path, v)
    assert r2.journal.problems and r2.already_sent(r._check(red)[0])
    assert r2.execute(red).status == hl.DUPLICATE_SUPPRESSED and len(v.sent) == 1


@pytest.mark.parametrize("bad", ["1e19", "1e-19", "1" * 41, "0." + "0" * 29 + "1", "9" * 65, "0E-1000", 10 ** 30, D("1E+999999")])
def test_p1_6_numbers_out_of_the_sane_range_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        hl.dec(bad)
    v = FakeVenue()
    res = hl_router(tmp_path, v).execute(hl_open(qty=bad, reduce_only=True))
    assert res.status == hl.INVALID and v.sent == []


def test_p1_6_ids_are_exact_past_28_digits():
    a, b = D("1.00000000000000000000000000001"), D("1.00000000000000000000000000002")
    assert hl._norm(a) == "1.00000000000000000000000000001" and hl._norm(D("1.500E+3")) == "1500"
    kw = dict(market_type="perp", reduce_only=False)
    ids = {derive_cloid("hyperliquid", "s", "BTC", "buy", q, "1", "n", **kw) for q in (a, b)}
    assert len(ids) == 2


def test_p1_7_a_dex_off_the_list_holds_openings_never_a_flatten(tmp_path):
    v = FakeVenue()
    r = hl_router(tmp_path, v, hip3_dexes=())
    tsla = dict(symbol="xyz:TSLA", price=D("250.1"), bid=D("250.0"), ask=D("250.2"), stop_loss_trigger=D("225"))
    assert "HIP3_DEX_NOT_ALLOWED" in r.execute(hl_open(**tsla)).reasons and v.sent == []
    flat = r.execute(hl_open(**tsla, action=hl.FLATTEN, side="sell"))
    assert flat.status == hl.FILLED and v.sent[-1]["symbol"] == "xyz:TSLA" and v.sent[-1]["reduce_only"] is True


@pytest.mark.parametrize("change", [dict(stop_loss_trigger=D("100000")),                                  # under the price, not the bid
                                    dict(side="sell", price=D("99950"), stop_loss_trigger=D("100000"))])  # over the price, not the ask
def test_p2_1_a_stop_must_clear_the_book_too(tmp_path, change):
    v = FakeVenue()
    assert "BAD_STOP" in hl_router(tmp_path, v).execute(hl_open(**change)).reasons and v.sent == []


def test_p2_2_small_validations(tmp_path):
    row = {"strategy_id": "a", "family": "trend", "venues": ["hyperliquid"], "max_notional_usd": "1000", "max_leverage": "2"}
    for bad in ({"exec_styles": []}, {"venues": "hyperliquid"}, {"exec_styles": "taker_ioc"}):
        with pytest.raises(ValueError):
            load_policies([{**row, **bad}])
    with pytest.raises(ValueError):
        hl._clean({"px": D("NaN")})
    hl.HashChainJournal(tmp_path / "c.jsonl", lambda: NOW).append("submit", {"cloid": "0xABCDEF"})
    assert hl.HashChainJournal(tmp_path / "c.jsonl", lambda: NOW).cloids == {"0xabcdef"}
    v = FakeVenue()
    r = hl_router(tmp_path, v)
    assert r.execute(hl_open(market_type="option", reduce_only=True)).reasons == ("BAD_MARKET_TYPE",)
    with pytest.raises(ValueError):
        r.set_margin("hyperliquid", {"equity_usd": D("1"), "used_margin_usd": D("0"), "recv_ms": NOW})
    with pytest.raises(ValueError):
        r.set_margin("binance", MarginSnapshot(D("1"), D("0"), NOW))
    with pytest.raises(ValueError):
        hl_router(tmp_path, v, name="x.jsonl", hip3_dexes="xyz")
    assert v.sent == []
