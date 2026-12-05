"""The mainnet HYPE spot leg (docs/design/mainnet_spot_leg.md): spot bought first, the short never past the spot held, sold only after the
short. Three layers: the leg's own rules on a stand-in venue; a seeded simulation of hl_core_exec.cycle through partial fills, refusals,
unread balances, HALT and FLATTEN (the property: never a naked short); and the armed loop end to end on REAL ccxt.hyperliquid with only HTTP
faked (tests/fake_hyperliquid.py), unified account. Default off: with the switch absent nothing is read, sent or journalled differently."""
from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pandas as pd
import pytest

from apex.desk.execution import Executioner, Fill, Order, Venue
from apex.desk.risk import RiskDecision, RiskLimits
from apex.live import hl_core_exec as hx
from apex.live import inflight
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import stack_exec as se
from apex.live.order_gate import OrderGate

ADDR = "0x" + "a" * 40
CID = "0x" + "1" * 32


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "spot-host")
    return tmp_path


# ------------------------------------------------------------------------------------------------ stand-ins
class Ex:
    """ccxt stand-in: sizes to HYPE spot's two decimals, records each order and what SENT held when it went."""

    def __init__(self, answer=None, raise_=None):
        self.urls = {"api": {"public": M.MAINNET_API, "private": M.MAINNET_API}}
        self.options, self.orders, self.sent_seen = {}, [], []
        self.answer, self.raise_ = answer or {"filled": 5.0, "average": 40.0}, raise_
        self.markets = {"HYPE/USDC:USDC": {"swap": True, "quote": "USDC", "base": "HYPE", "info": {"name": "HYPE"}}, "HYPE/USDC": {"spot": True}}

    def load_markets(self):
        return self.markets

    def amount_to_precision(self, sym, q):
        return math.floor(float(q) * 100 + 1e-9) / 100

    def price_to_precision(self, sym, p):
        return float(p)

    def create_order(self, sym, kind, side, amount, price, params):
        self.sent_seen.append(M.SENT.read_text(encoding="utf-8") if M.SENT.exists() else "")
        self.orders.append((sym, side, amount, price, dict(params)))
        if self.raise_ is not None:
            raise self.raise_
        return self.answer


class V:
    """The venue as MainnetSpot reads it: the last account read, a re-read, the HYPE leverage, and prices a refresh may move."""
    close_only, unread, pass_id, hedge = False, [], "pass", None

    def __init__(self, hype=0.0, usdc=5000.0, used=0.0, mid=40.0, lev=10.0, ex=None):
        self.ex, self._acct, self.fail_reads, self.reads = ex or Ex(), None, False, 0
        self.bal, self.mid, self.fresh_mid, self.lev = {"hype": hype, "usdc": usdc, "used": used}, mid, mid, lev

    def real_account(self):
        if self.fail_reads:
            raise ConnectionError("the exchange did not answer")
        self.reads += 1
        self._acct = {"equity": self.bal["usdc"], "spot_usdc": self.bal["usdc"], "margin_used": self.bal["used"], "spot_hype": self.bal["hype"]}
        if self.hedge is not None:
            self.hedge.read_again()
        return self._acct["equity"], {}, 0.0

    def leverage(self, coin):
        return self.lev

    def refresh(self):
        self.mid = self.fresh_mid

    def mids(self):
        return {"HYPE": self.mid}


def arm():
    M._save(M.ARMED, {"at": "now", "host": M.host_id()})


# ------------------------------------------------------------------------------------------------ default off (I6)
def test_with_the_switch_absent_the_leg_is_nospot_and_nothing_changes(here, monkeypatch):
    assert not hasattr(sw, "MAINNET_SPOT_HEDGE") or sw.MAINNET_SPOT_HEDGE is False     # ships off: the owner adds and flips it
    v = V()
    for mode in ("unifiedAccount", "default"):
        leg = M.spot_leg(v, mode)
        assert isinstance(leg, M.NoSpot) and M.sleeve_kwargs({"hedge_share": 0.3}, leg) == {} and v.hedge is None
    monkeypatch.setattr(sw, "MAINNET_SPOT_HEDGE", True, raising=False)
    assert isinstance(M.spot_leg(v, "default"), M.NoSpot)                            # a plain account never gets the leg (design note 1)
    assert isinstance(M.spot_leg(v, "unifiedAccount"), M.MainnetSpot) and v.first_open == hx.HEDGE_COIN
    monkeypatch.setattr(sw, "MAINNET_SPOT_HEDGE", "yes", raising=False)              # only True itself turns it on
    assert isinstance(M.spot_leg(V(), "unifiedAccount"), M.NoSpot)


def test_nospot_holds_nothing_and_refuses_to_trade_even_over_an_old_paper_file(here):
    """It inherited PaperSpot.trade: a hand-set "hedge": true could short the real perp against paper spot."""
    M.BOOK.mkdir(parents=True, exist_ok=True)
    (M.BOOK / "paper_spot.json").write_text(json.dumps({"qty": 50.0, "cash": -2000.0}))
    n = M.NoSpot(M.BOOK)
    assert (n.holding(), n.free_cash(), n.net_value(40.0)) == (0.0, 0.0, 0.0)
    ok, why = n.trade(1, 5.0, 40.0, CID)
    assert not ok and "no spot leg" in why and json.loads((M.BOOK / "paper_spot.json").read_text())["qty"] == 50.0
    for runner in M.MAINNET_RUNNERS:                                                  # the portfolio-margin hedge never runs on mainnet
        assert M.run_kwargs({**M.DEFAULTS, "runner": runner, "hedge": True})["hedge"] is False


@pytest.mark.parametrize("v,want", [(None, 0.0), (True, 0.0), ("0.2", 0.0), (float("nan"), 0.0), (-0.1, 0.0), (0.0, 0.0), (0.51, 0.0),
                                    (0.25, 0.25), (0.5, 0.5), (1, 0.0)])
def test_the_share_is_a_number_up_to_the_ceiling_and_anything_else_unwinds(v, want):
    assert M.hedge_share({} if v is None else {"hedge_share": v}) == want


def test_set_config_cannot_set_the_leg():
    with pytest.raises(ValueError, match="not settable"):
        M.set_config({"hedge_share": 0.2})
    with pytest.raises(ValueError, match="not settable"):
        M.set_config({"hedge": True})


@pytest.mark.parametrize("spot,short,target,state", [(0.0, 0.0, 25.0, "flat"), (25.0, 0.0, 25.0, "building"), (10.0, 10.0, 25.0, "building"),
                                                     (25.0, 24.9, 25.0, "held"), (25.0, 25.0, 0.0, "unwinding"), (5.0, 9.0, 25.0, "naked"),
                                                     (0.1, 0.1, 0.0, "flat")])
def test_the_state_is_read_from_what_is_held(spot, short, target, state):
    assert hx.hedge_state(spot, short, target, 40.0, 15.0) == state


# ------------------------------------------------------------------------------------------------ sizing from spot USDC (I3)
def test_a_buy_is_sized_from_spot_usdc_so_the_short_still_fits(here):
    s = M.MainnetSpot(V(usdc=5000.0, used=500.0, lev=10.0))
    assert s.free_cash() == pytest.approx((0.5 * 5000 - 500) / (0.5 + 0.1))
    assert M.MainnetSpot(V(usdc=5000.0, used=500.0, lev=1.0)).free_cash() == pytest.approx(2000 / 1.5)    # leverage unread: the smallest buy
    assert M.MainnetSpot(V(usdc=5000.0, used=3000.0)).free_cash() == 0.0
    assert M.MainnetSpot(V(usdc=10_000_000.0)).free_cash() == M.HEDGE_BUY_MAX_USD                         # one sweep a pass
    rng = random.Random(3)
    for _ in range(500):                                       # property: after the buy and its short, margin use is at most HEDGE_BUILD_MARGIN
        u, lev = rng.uniform(100, 2e6), rng.choice([1.0, 3.0, 5.0, 10.0])
        used = rng.uniform(0, u)
        b = M.MainnetSpot(V(usdc=u, used=used, lev=lev)).free_cash()
        assert 0.0 <= b <= u - used + 1e-6
        if b > 0:
            assert (used + b / lev) / (u - b) <= M.HEDGE_BUILD_MARGIN + 1e-9


def test_the_owners_own_hype_is_recorded_once_and_never_counted(here):
    v = V(hype=10.0)
    assert M.MainnetSpot(v).holding() == 0.0
    assert json.loads((M.BOOK / M.HEDGE_FILE).read_text())["outside"] == 10.0
    v.bal["hype"] = 35.0
    v.real_account()                                           # a later pass reads the account again
    assert M.MainnetSpot(v).holding() == 25.0                  # the sleeve's 25 only
    arm()
    v.bal["hype"] = 13.36                                      # 13.36 - 10.0 in floats is 3.3599999999999994: the sleeve's 3.36 is exact
    v.real_account()
    s = M.MainnetSpot(v)
    assert s.holding() == 3.36
    assert s.trade(-1, s.holding(), 40.0, CID)[0] and v.ex.orders[-1][2] == 3.36     # a whole sale leaves no 0.01 of dust
    (M.BOOK / M.HEDGE_FILE).write_text("\x00" * 20)            # lost: recorded again at the balance, so the sleeve reads 0 (the safe side)
    for p in M.BOOK.glob(M.HEDGE_FILE + ".bak"):
        p.unlink()
    assert M.MainnetSpot(v).holding() == 0.0


# ------------------------------------------------------------------------------------------------ the spot order (I4, I5)
def test_a_spot_order_is_on_disk_before_it_goes_and_never_goes_twice_under_one_id(here):
    arm()
    v = V()
    s = M.MainnetSpot(v)
    ok, why = s.trade(1, 5.0, 40.0, CID)
    cid = M.order_cloid(CID).lower()
    assert ok and why == "" and cid in v.ex.sent_seen[0]       # the in-flight record was written before create_order
    assert v.ex.orders[0][4] == {"clientOrderId": M.order_cloid(CID), "slippage": M.MAX_SLIPPAGE} and v.ex.orders[0][0] == hx.SPOT_SYMBOL
    assert inflight.read(M.SENT)[cid]["outcome"] == inflight.FILL
    ok, why = s.trade(1, 5.0, 40.0, CID)                       # a restart in the same pass: looked up, never sent again
    assert not ok and "already sent" in why and len(v.ex.orders) == 1


def test_an_exchange_refusal_closes_the_record_and_an_unanswered_order_stays_open_for_reconcile(here):
    ccxt = pytest.importorskip("ccxt")
    arm()
    v = V(ex=Ex(raise_=ccxt.InvalidOrder("hyperliquid Insufficient spot balance asset=10107")))
    ok, why = M.MainnetSpot(v).trade(1, 5.0, 40.0, CID)
    assert not ok and "InvalidOrder" in why and inflight.read(M.SENT)[M.order_cloid(CID).lower()]["outcome"] == inflight.REJECT
    v = V(ex=Ex(raise_=ccxt.NetworkError("hyperliquid timed out")))
    s = M.MainnetSpot(v)
    ok, why = s.trade(1, 5.0, 40.0, "0x" + "2" * 32)
    assert not ok and M.order_cloid("0x" + "2" * 32).lower() in {r["c"] for r in inflight.pending(M.SENT)}
    v.bal["hype"], v.fail_reads = 5.0, True                    # it filled after all, and the balance cannot be read: the lower bound holds
    assert s.holding() == 0.0
    v.fail_reads = False
    assert s.holding() == 5.0


def test_after_a_trade_an_unread_balance_is_never_read_as_more_than_it_can_be(here):
    """Property (failure mode F5): with re-reads failing at random, holding() is never above what the account truly holds."""
    arm()
    rng = random.Random(11)
    for seed in range(40):
        v = V(hype=0.0)
        s = M.MainnetSpot(v)
        for k in range(12):
            side = 1 if rng.random() < 0.6 or v.bal["hype"] < 1 else -1
            qty = round(rng.uniform(0.5, 6.0), 2)
            fill = rng.choice([0.0, 0.5, 1.0])
            v.fail_reads = False
            s.holding()
            n = len(v.ex.orders)
            v.ex.answer = {"filled": 1.0, "average": 40.0} if fill else {"filled": None, "average": None}
            s.trade(side, qty, 40.0, f"0x{seed:04x}{k:028x}")
            sent = v.ex.orders[-1][2] if len(v.ex.orders) > n else 0.0          # what went, after the venue's rounding
            v.bal["hype"] = max(0.0, v.bal["hype"] + side * sent * fill)       # part of it filled, or none (the answer may say nothing)
            v.fail_reads = rng.random() < 0.5
            assert s.holding() <= v.bal["hype"] + 1e-9


def test_a_buy_is_new_risk_and_a_sale_is_a_reduction(here):
    arm()
    v = V(hype=10.0)
    s = M.MainnetSpot(v)
    assert s.holding() == 0.0                                  # the owner's 10 recorded as outside the sleeve
    v.bal["hype"] = 13.0                                       # the sleeve holds 3 above them
    v.real_account()
    M.HALT.parent.mkdir(parents=True, exist_ok=True)
    M.HALT.write_text("x")
    ok, why = s.trade(1, 5.0, 40.0, CID)
    assert not ok and "reductions only" in why and v.ex.orders == []
    ok, _ = s.trade(-1, 8.0, 40.0, "0x" + "3" * 32)            # a sale goes under HALT, and never more than the sleeve's own 3
    assert ok and v.ex.orders[-1][1:3] == ("sell", 3.0)
    M.HALT.unlink()
    for attr in ("close_only", "unread"):
        w = V()
        setattr(w, attr, True if attr == "close_only" else ["spot"])
        ok, why = M.MainnetSpot(w).trade(1, 5.0, 40.0, CID)
        assert not ok and "reductions only" in why
    M.ARMED.unlink()
    assert M.MainnetSpot(V()).trade(-1, 1.0, 40.0, CID) == (False, "not armed")


def test_a_buy_is_priced_from_a_new_mid_and_held_to_the_band(here):
    """A stale book (failure mode F4): no new mid, or one over 100 bp from the decision's, and nothing is bought."""
    arm()
    v = V()
    v.fresh_mid = None
    assert M.MainnetSpot(v).trade(1, 5.0, 40.0, CID)[1].startswith("stale")
    v = V()
    v.fresh_mid = 40.0 * 1.02
    assert "price band" in M.MainnetSpot(v).trade(1, 5.0, 40.0, CID)[1] and v.ex.orders == []
    v = V()
    v.fresh_mid = 40.1
    assert M.MainnetSpot(v).trade(1, 5.0, 40.0, CID)[0] and v.ex.orders[0][3] == 40.1
    assert "minimum" in M.MainnetSpot(V()).trade(1, 0.2, 40.0, "0x" + "4" * 32)[1]


# ------------------------------------------------------------------------------------------------ the venue: equity and the backstop (I1)
def unified_post(usdc=5000.0, hype=0.0, perp=None, mids=None):
    def post(url, json=None, timeout=None):
        t = json["type"]
        if t == "clearinghouseState":
            pos = {} if json.get("dex") else (perp or {})
            return Resp({"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": [{"position": {"coin": c, "szi": str(q)}} for c, q in pos.items()]})
        if t == "userAbstraction":
            return Resp("unifiedAccount")
        if t == "spotClearinghouseState":
            return Resp({"balances": [{"coin": "USDC", "total": str(usdc), "hold": "0"}] + ([{"coin": "HYPE", "total": str(hype), "hold": "0"}] if hype else [])})
        if t == "extraAgents":
            return Resp([])
        if t == "subAccounts":                         # R-047: none
            return Resp(None)
        if t == "allMids":
            return Resp({} if json.get("dex") else (mids if mids is not None else {"HYPE": "40", "@107": "40"}))
        raise AssertionError(t)
    return post


class Resp:
    def __init__(self, j):
        self.j = j

    def raise_for_status(self):
        pass

    def json(self):
        return self.j


def sleeve_from_zero():
    """The sleeve first ran on an account with no spot HYPE: all of it is the sleeve's."""
    M._save(M.BOOK / M.HEDGE_FILE, {"outside": 0.0})


def test_the_legs_hype_is_valued_inside_the_cap_and_in_the_accounts_own_check(here):
    sleeve_from_zero()
    v = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0))
    assert v.account()[0] == 4000.0 and v.limit_equity() == 4000.0        # no leg: as before
    M.MainnetSpot(v)
    assert v.account()[0] == 5000.0 and v.limit_equity() == 5000.0        # 4,000 USDC + 25 HYPE at 40: a buy is not a loss
    big = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=9000.0, hype=25.0))
    M.MainnetSpot(big)
    assert big.account()[0] == 5000.0                                     # inside the cap, never on top of it
    blind = M.MainnetVenue(Ex(), ADDR, 5000.0, unified_post(usdc=4000.0, hype=25.0, mids={"BTC": "1"}))
    M.MainnetSpot(blind)
    assert blind.account()[0] == 4000.0                                   # no HYPE price: the book reads low, never fails
    assert blind.limit_equity() == 4000.0                                 # W62 A-15: the leg counts 0, the account's check still runs


def test_the_venue_refuses_a_hype_short_past_the_spot_held_plus_the_coin_cap(here, monkeypatch):
    arm()
    sleeve_from_zero()
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side, slippage=None: mid)
    v = M.MainnetVenue(Ex(answer={"filled": 1.0, "average": 40.0}), ADDR, 5000.0, unified_post(usdc=4960.0, hype=1.0))
    monkeypatch.setattr(v, "openable", lambda: {"HYPE"})
    M.MainnetSpot(v)
    v.real_account()
    room = 1.0 + M.MAX_COIN * 5000.0 / 40.0                               # 1 HYPE of spot plus the carry book's own 5 %
    f = v.submit(Order("HYPE", -1, room + 1.0, False, 40.0, CID))
    assert not f.ok and "naked short refused" in f.error and v.ex.orders == []
    assert v.submit(Order("HYPE", -1, 1.0, False, 40.0, "0x" + "5" * 32)).ok
    f = v.submit(Order("HYPE", -1, room - 0.5, False, 40.0, "0x" + "6" * 32))     # this pass's own fill counts: 1 + room - 0.5 is past it
    assert not f.ok and "naked" in f.error
    assert v.submit(Order("HYPE", 1, 1.0, True, 40.0, "0x" + "7" * 32)).ok        # a reduction is never refused


def test_the_gate_judges_the_hedge_coins_cap_net_of_its_spot_only_when_asked(here):
    # Purely risk-reducing hedge short (qty <= spot_qty) always passes regardless of net_spot
    d_red = RiskDecision(True, {"HYPE": -0.2}, cycle_id="c")
    for net in (False, True):
        (Path("g_red") / str(net)).mkdir(parents=True, exist_ok=True)
        g = OrderGate(Path("g_red") / str(net), pd.Timestamp("2026-11-26 10:00"), 0.05, 1000.0, 0.03)
        g.spot_qty, g.net_spot = 5.0, net
        passed, blocked, _ = g.check([Order("HYPE", -1, 5.0, False, 40.0, "c1")], d_red, 1000.0, {})
        assert bool(passed) and blocked == {}
    # Non-reducing short past spot (6 > 5: net -0.04 <= 0.05, gross -0.24 > 0.05) still respects net_spot
    d = RiskDecision(True, {"HYPE": -0.25}, cycle_id="c")
    for net, ok in ((False, False), (True, True)):
        (Path("g") / str(net)).mkdir(parents=True, exist_ok=True)
        g = OrderGate(Path("g") / str(net), pd.Timestamp("2026-11-26 10:00"), 0.05, 1000.0, 0.03)
        g.spot_qty, g.net_spot = 5.0, net
        passed, blocked, _ = g.check([Order("HYPE", -1, 6.0, False, 40.0, "c1")], d, 1000.0, {})
        assert bool(passed) is ok and (net or "coin cap" in blocked["HYPE"])


def test_the_hedge_short_is_the_first_opening_and_the_order_is_otherwise_as_before():
    class P(Venue):
        name = "p"

        def account(self):
            return 1000.0, {}

        def mids(self):
            return {"AAA": 10.0, "BTC": 100.0, "HYPE": 40.0}

        def tradable(self):
            return {"AAA", "BTC", "HYPE"}

        def submit(self, o):
            return Fill(o.coin, True, o.qty, o.mid)
    d = RiskDecision(True, {"AAA": 0.1, "BTC": 0.1, "HYPE": -0.2}, cycle_id="c")
    v = P()
    assert [o.coin for o in Executioner(v).plan(d, 1000.0, {}, v.mids(), v.tradable()).orders] == ["AAA", "BTC", "HYPE"]
    v.first_open = "HYPE"
    assert [o.coin for o in Executioner(v).plan(d, 1000.0, {"AAA": 20.0}, v.mids(), v.tradable()).orders] == ["AAA", "HYPE", "BTC"]   # reductions still first


# ------------------------------------------------------------------------------------------------ seeded simulation of the cycle (I1, I2, I4)
class SimVenue(Venue):
    """A unified account in miniature: USDC, perps marked to the price, and the spot leg's HYPE valued in the equity as MainnetVenue does.
    Orders part-fill or are refused at random."""
    name, min_order_usd, first_open = "sim-venue", 10.0, hx.HEDGE_COIN

    def __init__(self, rng):
        self.rng, self.usdc, self.pos, self.spot_q = rng, 10_000.0, {}, 0.0
        self.px = {"HYPE": 40.0, "BTC": 100_000.0, "ETH": 3_000.0}
        self.p_part, self.p_refuse = 0.0, 0.0

    def account(self):
        return self.usdc + self.spot_q * self.px["HYPE"], dict(self.pos)

    def mids(self):
        return dict(self.px)

    def tradable(self):
        return set(self.px)

    def move(self, sigma):
        for c, old in list(self.px.items()):
            new = old * math.exp(self.rng.gauss(0.0, sigma))
            self.usdc += self.pos.get(c, 0.0) * (new - old)
            self.px[c] = new

    def submit(self, o):
        if self.rng.random() < self.p_refuse:
            return Fill(o.coin, False, error="refused")
        q = o.qty * (self.rng.uniform(0.2, 0.9) if self.rng.random() < self.p_part else 1.0)
        if o.reduce_only:
            q = min(q, abs(self.pos.get(o.coin, 0.0)))
        n = self.pos.get(o.coin, 0.0) + o.side * q
        self.pos = {**self.pos, o.coin: n} if abs(n) > 1e-12 else {c: x for c, x in self.pos.items() if c != o.coin}
        self.usdc -= q * self.px[o.coin] * 4.5e-4
        return Fill(o.coin, True, q, self.px[o.coin])


class SimSpot:
    nets_hedge = True

    def __init__(self, v, rng):
        self.v, self.rng, self.p_part, self.p_fail, self.p_unread = v, rng, 0.0, 0.0, 0.0

    def holding(self):
        if self.rng.random() < self.p_unread:
            raise ConnectionError("spot balance not read")
        return self.v.spot_q

    def free_cash(self):
        return max(0.0, 0.4 * self.v.usdc)

    def net_value(self, px):
        return 0.0

    def trade(self, side, qty, px, cloid):
        if self.rng.random() < self.p_fail:
            return False, "refused"
        q = qty * (self.rng.uniform(0.2, 0.9) if self.rng.random() < self.p_part else 1.0)
        q = min(q, self.v.spot_q) if side < 0 else q
        self.v.spot_q += side * q
        self.v.usdc -= side * q * px + q * px * 7e-4
        return True, ""


def test_property_the_cycle_never_leaves_a_naked_short_through_partial_fills_refusals_and_unread_balances(here, monkeypatch):
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    limits = RiskLimits(max_gross=M.MAX_GROSS, max_coin=M.MAX_COIN, max_turnover=M.MAX_TURNOVER, max_data_age_h=48.0)
    states = set()
    for seed in range(14):
        rng = random.Random(seed)
        v = SimVenue(rng)
        s = SimSpot(v, rng)
        state = Path(f"sim/{seed}")
        state.mkdir(parents=True, exist_ok=True)
        share = rng.choice([0.1, 0.25, 0.4])
        now = pd.Timestamp("2026-11-24 01:00")
        for k in range(16):
            v.p_part, v.p_refuse = rng.choice([0.0, 0.5]), rng.choice([0.0, 0.0, 0.3])
            s.p_part, s.p_fail, s.p_unread = rng.choice([0.0, 0.5]), rng.choice([0.0, 0.3]), rng.choice([0.0, 0.0, 0.15])
            for name, p in (("HALT", 0.15), ("FLATTEN", 0.1)):
                f = state / name
                f.write_text("x") if rng.random() < p else f.unlink(missing_ok=True)
            if rng.random() < 0.15:
                share = rng.choice([0.0, 0.1, 0.25, 0.4])
            t = {"as_of": str((now - pd.Timedelta(days=1)).date()), "binance_sleeve_perps": {"BTC": 0.04, "ETH": -0.04},
                 "hype_sleeve": {"spot_HYPE": share, "perp_HYPE": -share}}
            spot_before, halted = v.spot_q, (state / "HALT").exists() and not (state / "FLATTEN").exists()
            rec = hx.cycle(v, s, t, state, now, limits=limits, max_dd=0.95, max_day=0.95, max_order_frac=se.MAX_ORDER_FRAC)
            short = max(-v.pos.get("HYPE", 0.0), 0.0)
            assert short <= v.spot_q * (1 + 1e-9) + 1e-9, (seed, k, rec.get("notes"))     # I1: never a naked short
            assert v.spot_q >= -1e-12
            if halted:
                assert v.spot_q <= spot_before + 1e-12                                     # HALT: no buy
            if rec.get("hedge"):
                states.add(rec["hedge"]["state"])
                assert rec["hedge"]["state"] != "naked"
            if (state / "FLATTEN").exists() and v.p_part == v.p_refuse == s.p_part == s.p_fail == s.p_unread == 0.0:
                eq = v.account()[0]                                                        # I4: a flatten that fills closes both legs
                assert v.pos == {} and v.spot_q * v.px["HYPE"] <= max(hx.BAND * eq, 0.0) + 1e-6      # (spot dust under the band stays)
            now += pd.Timedelta(hours=1)
            v.move(0.03)
    assert {"held", "building"} <= states                                                   # the simulation reached the states it should


# ------------------------------------------------------------------------------------------------ end to end: real ccxt, fake exchange
@pytest.fixture
def live(here, monkeypatch):
    fakehl = pytest.importorskip("tests.fake_hyperliquid")
    pytest.importorskip("ccxt")
    from eth_account import Account
    from apex.desk import execution as E
    from apex.live import dynamic
    key = "0x" + "3" * 64
    agent = Account.from_key(key).address.lower()
    w = fakehl.standard_world(main_addr=ADDR, agent=agent)
    w.nets["main"].acct(ADDR).mode = "unifiedAccount"
    real_info = w.info

    def info(n, b):                                    # spotMeta's tokens by position, as mainnet lists them (read 2026-11-26: tokens[150]
        out = real_info(n, b)                          # is HYPE, @107 is [150, 0]); ccxt finds a pair's base at tokens[150], and the
        if b.get("type") in ("spotMeta", "spotMetaAndAssetCtxs"):     # fake's two-entry list left HYPE/USDC unlisted
            meta = out if b["type"] == "spotMeta" else out[0]
            have = {t["index"]: t for t in meta["tokens"]}
            meta["tokens"] = [have.get(i, {**have[0], "name": f"T{i}", "index": i}) for i in range(max(have) + 1)]
        return out
    monkeypatch.setattr(w, "info", info)
    fakehl.install(w, monkeypatch)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    monkeypatch.setattr(hx, "MIDS_WAITS_S", (0.0, 0.0, 0.0), raising=False)
    monkeypatch.setattr(E, "SLICE_PAUSE_S", 0.0, raising=False)
    monkeypatch.setattr(sw, "MAINNET_SPOT_HEDGE", True, raising=False)
    said = []
    monkeypatch.setattr(M, "_alert", lambda msg: said.append(msg) or True)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    M.set_config({"address": ADDR, "agent_address": agent})
    M._save(M.CONFIG, {**M.config(), "hedge_share": 0.2})
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("# the owner's launcher", encoding="utf-8")
    t = Path("state/hl_core_exec/stack_combo/testnet")
    t.mkdir(parents=True, exist_ok=True)
    (t / "testnet_status.json").write_text(json.dumps({"ran": now.isoformat(), "status": "ok"}))
    (t / "journal.jsonl").write_text(json.dumps({"ran": now.isoformat(), "failed": 0, "fills": [{"coin": "BTC", "ok": True}]}) + "\n")
    p = Path("state/fund/hl_shadow/stack_n_targets.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"as_of": str((now - pd.Timedelta(days=1)).date()), "binance_sleeve_perps": {"BTC": 0.10, "ETH": -0.10},
                             "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}))
    dynamic.approve("all")
    M._save(M.ARMED, {"at": now.isoformat(), "by": "owner", "cap_usd": 5000.0, "runner": "stack_combo", "host": M.host_id()})
    env = {"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": key, "APEX_HOST_ID": "spot-host"}
    return w, w.nets["main"].acct(ADDR), env, said


def last_journal():
    return json.loads((M.BOOK / "journal.jsonl").read_text().strip().splitlines()[-1])


def legs(ac):
    return ac.spot.get("HYPE", 0.0), max(-ac.pos.get("HYPE", {}).get("szi", 0.0), 0.0)


def test_e2e_the_first_pass_buys_spot_first_then_shorts_up_to_it_and_the_next_passes_only_watch(live):
    w, ac, env, said = live
    r = M.one_pass(env=env)
    spot, short = legs(ac)
    assert r["status"] == "traded" and r["failed"] == 0 and r["trigger"].startswith("spot leg")
    assert spot == pytest.approx(0.2 * 5000.0 / 40.0, rel=0.01) and 0 < short <= spot and (spot - short) * 40.0 < 15.0
    coins = [f["coin"] for f in ac.fills]
    assert coins[0] == "@107" and coins[1] == "HYPE"            # spot first, then the short as the first opening
    assert all(f["cloid"].startswith(M.ORDER_PREFIX) for f in ac.fills)
    j = last_journal()
    assert j["hedge"]["state"] == "held" and j["spot_orders"][0]["ok"] and not M.risk_tripped()
    assert json.loads((M.BOOK / M.HEDGE_FILE).read_text())["outside"] == 0.0
    n = len(ac.fills)
    assert M.one_pass(env=env, limits_only=True)["status"] == "watched"
    assert M.one_pass(env=env)["status"] == "watched" and len(ac.fills) == n and said == []


def test_e2e_legging_leaves_a_plain_long_the_owner_hears_of_and_the_next_pass_shorts(live, monkeypatch):
    w, ac, env, said = live
    net, real, block = w.nets["main"], w.nets["main"].execute, [True]
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", False)           # off for the first two passes (it ships on since the owner's 2026-12-01 sign-off)

    def refuse_hype_short(a, coin, is_buy, sz, px, ro, cl, trigger=None):
        if coin == "HYPE" and not ro and block[0]:
            return {"error": "Insufficient margin to place order. asset=3"}
        return real(a, coin, is_buy, sz, px, ro, cl, trigger=trigger)
    monkeypatch.setattr(net, "execute", refuse_hype_short)
    M.one_pass(env=env)
    spot, short = legs(ac)
    assert spot > 20 and short == 0.0 and last_journal()["hedge"]["state"] == "building"     # long only: never short without spot
    assert any("differ by 1%" in m for m in said)
    block[0] = False
    n = len(ac.fills)
    M.one_pass(env=env)                                         # the same hour's pass: the refused short's id is in SENT, never sent again
    assert len(ac.fills) == n and legs(ac)[1] == 0.0
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)            # a new id for it (DST-4); with the switch off, the next hour's
    r = M.one_pass(env=env)
    spot2, short2 = legs(ac)
    assert r["trigger"].startswith("spot leg") and spot2 == spot and 0 < short2 <= spot2 and last_journal()["hedge"]["state"] == "held"


def test_e2e_a_short_taken_by_an_exchange_stop_is_hedged_again_at_the_next_full_pass(live, monkeypatch):
    w, ac, env, said = live
    M.one_pass(env=env)
    spot, _ = legs(ac)
    ac.pos.pop("HYPE")                                          # what a filled reduce-only stop leaves: the spot, no short
    assert M.one_pass(env=env, limits_only=True)["status"] == "watched"     # limits passes do not build
    monkeypatch.setattr(sw, "CYCLE_ID_SUFFIX", True)            # the same hour: the first short's id never goes again, so a new one (DST-4)
    r = M.one_pass(env=env)
    assert "net of its spot" in r["trigger"] and 0 < legs(ac)[1] <= spot


def test_e2e_flatten_closes_the_short_before_the_spot_and_never_sells_the_owners_hype(live):
    w, ac, env, said = live
    ac.spot["HYPE"] = 10.0                                      # the owner's own, held before the sleeve first ran
    M.one_pass(env=env)
    spot, short = legs(ac)
    assert spot == pytest.approx(10.0 + 25.0, rel=0.01) and 0 < short <= spot - 10.0
    n = len(ac.fills)
    M.FLATTEN.write_text("x")
    r = M.one_pass(env=env)
    after = [f["coin"] for f in ac.fills[n:]]
    assert r["status"] == "flattened" and ac.pos == {} and ac.spot["HYPE"] == pytest.approx(10.0)
    assert after.index("HYPE") < after.index("@107")            # the short came off first


def test_e2e_a_share_set_to_zero_unwinds_at_the_next_full_pass(live):
    w, ac, env, said = live
    M.one_pass(env=env)
    M._save(M.CONFIG, {**M.config(), "hedge_share": 0})
    r = M.one_pass(env=env)
    assert r["trigger"].startswith("spot leg") and legs(ac) == (pytest.approx(0.0, abs=0.01), 0.0)
    assert last_journal()["hedge"]["state"] == "flat"


def test_e2e_an_unread_spot_balance_holds_the_pass_before_anything_is_sent(live):
    w, ac, env, said = live
    w.fail_types = {"spotClearinghouseState"}
    before = len(w.log_actions)
    r = M.one_pass(env=env)
    assert r["status"] == "held" and len(w.log_actions) == before and legs(ac) == (0.0, 0.0)


def test_e2e_a_spot_order_whose_answer_was_lost_is_never_resent_and_nothing_is_shorted_against_it(live, monkeypatch):
    """Disconnect mid-build: the connection drops before the spot order reaches the book. Its record stays open, the pass in the same hour
    finds its id already sent and buys nothing, and no short goes against spot that is not there."""
    import requests
    w, ac, env, said = live
    real = w.exchange

    def drop_spot(n, body):
        if any(int(o.get("a", -1)) >= 10000 for o in (body.get("action") or {}).get("orders") or []):
            raise requests.ConnectionError("fake Hyperliquid: connection reset")
        return real(n, body)
    monkeypatch.setattr(w, "exchange", drop_spot)
    M.one_pass(env=env)
    assert legs(ac) == (0.0, 0.0)
    spot_ids = [r["c"] for r in inflight.pending(M.SENT) if r.get("coin") == hx.SPOT_SYMBOL]
    assert len(spot_ids) == 1
    monkeypatch.setattr(w, "exchange", real)
    M.one_pass(env=env)
    j = last_journal()
    assert legs(ac) == (0.0, 0.0) and any("already sent" in str(o.get("error")) for o in j["spot_orders"])


def test_e2e_the_dry_run_shows_the_spot_buy_and_the_short_it_would_send(live):
    w, ac, env, said = live
    before = len(w.log_actions)
    d = M.dry_run()
    assert d["ok"] and len(w.log_actions) == before and d["spot_leg"]["share"] == 0.2
    assert d["spot_leg"]["spot_orders"][0]["side"] == 1 and d["spot_leg"]["hedge"]["state"] == "held"
    hype = [x for x in d["legs"] if x["coin"] == "HYPE"]
    assert hype and hype[0]["side"] == -1 and hype[0]["usd"] == pytest.approx(1000.0, rel=0.02)
