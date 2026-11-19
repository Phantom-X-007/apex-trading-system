"""Whole closes the testnet book cannot take (2026-11-18: MORPHO, AERO, XPL and WLFI, $4-8k each, found nothing inside 2 % for five and
more hourly passes, while each paid 500-1,300 %/yr of testnet funding). What happens to them now, and the escalation behind the owner's
switch file state/testnet/EXIT_ESCALATE (NEEDS OWNER GO). Stand-in exchange and info endpoint only: nothing here reaches a network."""
import json

import pytest

from apex import hl_status
from apex.desk import execution as E
from apex.desk.execution import BOOK_SKIP, Order
from apex.live import stack_exec as s
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (margin modes, USDC rates and the lock kept off the network and the PC)


class Ex(X.FakeEx):
    """The stand-in exchange, taking any slippage and recording what each order was sent with."""

    def create_order(self, sym, kind, side, amount, price, params):
        self.slips = getattr(self, "slips", []) + [(sym.split("/")[0], params["slippage"], params["reduceOnly"])]
        return X.FakeEx.create_order(self, sym, kind, side, amount, price, {**params, "slippage": "0.005"})


M = X.TN_MIDS["ETH"]
lv = lambda *rows: [{"px": str(p), "sz": str(q), "n": 1} for p, q in rows]


def go(tmp_path, ex, now, eth=-0.1, force=False):
    """One testnet pass of stack_c, with ETH's carry weight as given."""
    t = tmp_path / "targets.json"
    t.write_text(json.dumps({**X.BASE, "binance_sleeve_perps": {"BTC": 0.1, "ETH": eth}}), encoding="utf-8")
    kw = {"state": tmp_path / "stack_c", "targets_path": t, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    if force:
        kw["force"] = True
    return tn.run_testnet("stack_c", kw, s.run, now=now, env=X.KEYS, post=X.fake_info(ex), exchange=ex, mids_fn=lambda: X.MIDS,
                          rates_fn=lambda: {c: 0.0 for c in X.MIDS})


def stuck_file(tmp_path):
    p = tmp_path / "stack_c" / "testnet" / tn.STUCK
    return json.loads(p.read_text(encoding="utf-8"))["coins"] if p.exists() else None


def short_eth_then_close_into(tmp_path, ask_away):
    """Opens the book (ETH short), then the carry drops ETH while the testnet's ETH asks rest only ask_away above its mid."""
    ex = Ex()
    assert go(tmp_path, ex, X.SAT)["status"] == "traded" and ex.pos["ETH"] < 0
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * (1 + ask_away), 5_000))]}
    r = go(tmp_path, ex, X.SAT + X.HOUR, eth=0.0, force=True)
    assert r["status"] == "traded" and r["failed"] == 0 and r["skipped"]["ETH"].startswith(BOOK_SKIP) and ex.pos["ETH"] < 0
    return ex


def test_a_reduction_the_book_could_not_take_is_tried_again_the_next_hour_and_never_recorded_as_applied(tmp_path):
    """Finding 1 (2026-11-18). A book skip is not a failure, so the cycle 'did its job' and the next 20 hours were only watched: the leg
    the targets dropped stayed held, paying testnet funding, until the schedule or a forced pass traded again. Now the coin is due the
    next hour (trigger 'exit retry') for as long as the account holds it and the book cannot take it, and then no more."""
    ex = short_eth_then_close_into(tmp_path, 0.026)
    last = json.loads((tmp_path / "stack_c" / "testnet" / "last_run.json").read_text(encoding="utf-8"))
    assert last["exits_due"] == {"ETH": 1}                                        # passes it has been due
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=0.0)
    assert r["status"] == "exited" and r["trigger"] == "exit retry" and ex.pos["ETH"] < 0
    ex.books = {}                                                                  # the book is back
    r = go(tmp_path, ex, X.SAT + 3 * X.HOUR, eth=0.0)
    assert r["trigger"] == "exit retry" and not ex.pos.get("ETH")
    assert go(tmp_path, ex, X.SAT + 4 * X.HOUR, eth=0.0)["status"] == "watched"    # done: nothing due any more


def test_a_trim_the_book_could_not_take_is_due_too_and_a_sleeve_reduction_keeps_its_old_record(tmp_path):
    ex = Ex()
    go(tmp_path, ex, X.SAT)
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * 1.02, 5_000))]}                 # nothing inside the 0.9 % a trim may pay
    r = go(tmp_path, ex, X.SAT + X.HOUR, eth=-0.05, force=True)
    assert r["skipped"]["ETH"].startswith(BOOK_SKIP) and r["orders"][0]["reduce_only"]
    assert go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=-0.05)["trigger"] == "exit retry"
    rec = {"orders": [{"coin": "AAA", "reduce_only": True}, {"coin": "BBB", "reduce_only": False}],
           "fills": [{"ok": False, "error": BOOK_SKIP + " within 0.9%"}, {"ok": False, "error": BOOK_SKIP + " within 0.9%"}],
           "skipped": {"AAA": BOOK_SKIP + " within 0.9%", "BBB": BOOK_SKIP + " within 0.9%"}}
    left = s.reduce_skips(rec)
    assert left == {"AAA"}                                                         # an opening order that found no book is not an exit
    out = s.applied_extras(rec, {"AAA": 0.0, "BBB": 0.2}, {"AAA": -0.1, "BBB": 0.1}, under_min=True, retry=left)
    assert out == {"AAA": -0.1, "BBB": 0.2}                                        # the exit keeps its old weight, so the sleeves see it as due
    assert s.applied_extras(rec, {"AAA": 0.0, "BBB": 0.2}, {"AAA": -0.1, "BBB": 0.1}) == {"AAA": -0.1, "BBB": 0.1}     # paper: as before


def test_the_stuck_close_is_recorded_and_raises_an_alert_from_its_second_hour(tmp_path):
    """Recorded with or without the switch: it changes no order. hl_status alerts only on failed orders, and a book skip is not one,
    so a $7.7k MORPHO close stuck for hours raised nothing (the 2026-11-17 book read turned the old 'could not match' failure into a skip)."""
    ex = short_eth_then_close_into(tmp_path, 0.026)
    rec = stuck_file(tmp_path)
    assert set(rec) == {"ETH"} and rec["ETH"]["n"] == 1 and rec["ETH"]["usd"] > 0
    t = tmp_path / "stack_c" / "testnet"
    assert tn.stuck_alerts(t) == []                                                # one hour is not yet a pattern
    go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=0.0, force=True)
    assert stuck_file(tmp_path)["ETH"]["n"] == 2
    go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=0.0, force=True)                     # a second pass in the same hour (the fast watch) is not a new hour
    assert stuck_file(tmp_path)["ETH"]["n"] == 2
    alerts = tn.stuck_alerts(t)
    assert len(alerts) == 1 and "ETH" in alerts[0] and "2 hourly passes" in alerts[0] and "EXIT_ESCALATE" in alerts[0]
    d = tmp_path / "stack_c"
    (t / tn.STATUS).write_text(json.dumps({"ran": X.SAT.isoformat(), "status": "ok"}), encoding="utf-8")
    _, bad = hl_status.testnet_lines("stack_c", d, X.SAT + 2 * X.HOUR)
    assert any("ETH" in b and "nothing to trade against" in b for b in bad)
    assert ("ETH", "0.0265", True) not in getattr(ex, "slips", [])                 # without the switch the band never widened


def test_with_the_switch_a_stuck_whole_close_is_retried_every_hour_and_its_band_widens_from_the_third(tmp_path, monkeypatch):
    ex = short_eth_then_close_into(tmp_path, 0.026)                               # hour 1: nothing inside 2 %
    tn.EXIT_SWITCH.write_text("", encoding="utf-8")
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=0.0)                             # hour 2: retried (exits_due), still at 2 %
    assert r["status"] == "exited" and r["trigger"] == "exit retry" and ex.pos["ETH"] < 0
    assert stuck_file(tmp_path)["ETH"]["n"] == 2
    r = go(tmp_path, ex, X.SAT + 3 * X.HOUR, eth=0.0)                             # hour 3: 3 %, which reaches the asks at 2.6 %
    assert not ex.pos.get("ETH") and ex.slips[-1] == ("ETH", "0.0265", True)
    assert stuck_file(tmp_path) == {}                                              # closed: the record is gone
    assert go(tmp_path, ex, X.SAT + 4 * X.HOUR, eth=0.0)["status"] == "watched"    # and nothing is forced any more


def test_the_band_steps_to_its_cap_and_the_close_is_tried_every_hour_while_it_is_stuck(tmp_path):
    ex = short_eth_then_close_into(tmp_path, 0.06)                                # past every step
    tn.EXIT_SWITCH.write_text("", encoding="utf-8")
    v = tn.StackTestnetVenue.__new__(tn.StackTestnetVenue)
    v.state = tmp_path / "stack_c" / "testnet"
    caps = []
    for h in range(2, 8):
        r = go(tmp_path, ex, X.SAT + h * X.HOUR, eth=0.0)
        assert r["status"] == "exited" and ex.pos["ETH"] < 0
        v.__dict__.pop("_stuck_rec", None)
        caps.append(v.close_cap("ETH"))
    assert caps == [0.03, 0.04, 0.05, 0.05, 0.05, 0.05] and max(caps) == tn.STUCK_SLIP_MAX
    assert stuck_file(tmp_path)["ETH"]["n"] == 7
    assert go(tmp_path, ex, X.SAT + 8 * X.HOUR, eth=0.0)["trigger"] == "exit retry"     # still due every hour, and the alert stays
    assert tn.stuck_alerts(tmp_path / "stack_c" / "testnet")


def test_only_a_whole_close_is_ever_widened(tmp_path):
    """A trim and an opening order keep OPEN_SLIP_MAX whatever the record says; a whole close without the switch keeps 2 %."""
    ex = Ex()
    v, _ = X.tn_open(tmp_path, ex)
    v.state.mkdir(parents=True, exist_ok=True)
    tn.hx._save(v.state / tn.STUCK, {"coins": {"ETH": {"n": 5, "hour": "x", "since": "x", "usd": 1.0}}})
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * 1.045, 5_000))]}
    close = Order("ETH", 1, 2.0, True, M, "0x" + "2" * 32)
    ex.pos["ETH"] = -2.0
    assert v.book_slippage(close, 2.0) == (None, 0.0)                              # switch off: 2 %, as today
    tn.EXIT_SWITCH.write_text("", encoding="utf-8")
    v.__dict__.pop("_stuck_rec", None)
    assert v.book_slippage(close, 2.0)[0] == "0.0455"                              # switch on, fifth hour: up to 5 %
    ex.pos["ETH"] = -10.0                                                          # a trim: never past 0.9 %
    assert v.book_slippage(close, 2.0) == (None, 0.0)
    assert v.book_slippage(Order("ETH", 1, 2.0, False, M, "0x" + "3" * 32), 2.0) == (None, 0.0)


def test_the_record_is_dropped_when_the_targets_want_the_leg_again(tmp_path):
    ex = short_eth_then_close_into(tmp_path, 0.06)
    assert stuck_file(tmp_path)["ETH"]["n"] == 1
    go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=-0.1, force=True)                    # the carry holds ETH again: no close is due
    assert stuck_file(tmp_path) == {}


def test_a_flatten_that_could_not_close_a_leg_says_so(tmp_path):
    """01:55-02:10 on 2026-11-18: three operator-flatten passes were journalled 'flattened', failed 0, with MORPHO and WLFI still held."""
    ex = Ex()
    go(tmp_path, ex, X.SAT)
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * 1.06, 5_000))]}
    (tmp_path / "stack_c" / "testnet" / "FLATTEN").write_text("", encoding="utf-8")
    r = go(tmp_path, ex, X.SAT + X.HOUR)
    assert r["status"] == "flatten_incomplete" and r["unclosed"] == 1 and ex.pos["ETH"] < 0 and not ex.pos.get("BTC")
    assert r["failed"] == 0                                         # not a failed order: mainnet.testnet_health keeps the owner's thin-book rule
    assert r["flatten_left"] == ["ETH"] and any(n.startswith("FLATTEN INCOMPLETE: ETH still held") and BOOK_SKIP in n for n in r["notes"])
    t = tmp_path / "stack_c" / "testnet"
    last = json.loads((t / "last_run.json").read_text(encoding="utf-8"))
    assert last["status"] == "flatten_incomplete" and last["unclosed"] == 1
    (t / tn.STATUS).write_text(json.dumps({"ran": X.SAT.isoformat(), "status": "ok"}), encoding="utf-8")
    _, bad = hl_status.testnet_lines("stack_c", tmp_path / "stack_c", X.SAT + X.HOUR)
    assert any("flatten left 1 position" in b for b in bad)
    ex.books = {}
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR)                        # FLATTEN still there: the next pass closes what is left
    assert r["status"] == "flattened" and not ex.pos.get("ETH") and "unclosed" not in r


def test_a_paper_flatten_is_journalled_as_before(tmp_path):
    from apex.live import hl_core_exec as hx
    state = tmp_path / "p"
    v = s.FundedPaperVenue(state, lambda: X.MIDS, lambda: {}, X.SAT)
    v.s["qty"] = {"BTC": 1.0}
    v.s["px"] = dict(X.MIDS)
    (state / "FLATTEN").write_text("", encoding="utf-8")
    r = hx.cycle(v, hx.PaperSpot(state), {**X.BASE, "as_of": "2026-11-07"}, state, X.SAT)
    assert r["status"] == "flattened" and "unclosed" not in r


def test_a_book_skip_names_the_band_it_was_really_tried_at(tmp_path):
    ex = Ex()
    v, _ = X.tn_open(tmp_path, ex)
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * 1.06, 5_000))]}
    ex.pos["ETH"] = -10.0
    trim = v.submit(Order("ETH", 1, 2.0, True, M, "0x" + "4" * 32))
    assert trim.error == BOOK_SKIP + " within 0.9% of the price on this book"      # a trim was never offered 2 %
    ex.pos["ETH"] = -2.0
    whole = v.submit(Order("ETH", 1, 2.0, True, M, "0x" + "5" * 32))
    assert whole.error == BOOK_SKIP + " within 0.9% of the price on this book (2% for a whole close)"


def test_the_app_shows_an_incomplete_flatten_as_bad():
    from apex.app import data as D
    assert D._step_summary("testnet", {"status": "flatten_incomplete", "trigger": "operator flatten"})[1] == "bad"
    assert D._step_summary("testnet", {"status": "flattened", "trigger": "operator flatten"})[1] == "ok"


class PartEx(Ex):
    """Fills a reduce-only order only in part (share), as a thin book does; everything else in full."""
    share = 0.5

    def create_order(self, sym, kind, side, amount, price, params):
        if params.get("reduceOnly"):
            amount = float(amount) * self.share
        return Ex.create_order(self, sym, kind, side, amount, price, params)


def test_a_partly_filled_exit_is_due_again_the_next_hour_and_not_recorded_as_applied(tmp_path):
    """Review of 2026-11-18: an exit that filled in part counted as done (the testnet recorded part fills for openings only; mainnet takes any
    fill as success), so the rest waited for the schedule. stack_exec.run marks it due, for every venue with a minimum order (testnet, mainnet)."""
    ex = PartEx()
    PartEx.share = 1.0
    go(tmp_path, ex, X.SAT)
    PartEx.share = 0.5
    r = go(tmp_path, ex, X.SAT + X.HOUR, eth=0.0, force=True)
    assert r["failed"] == 0 and ex.pos["ETH"] < 0 and r["fills"][0]["ok"]           # the venue called it a success
    last = json.loads((tmp_path / "stack_c" / "testnet" / "last_run.json").read_text(encoding="utf-8"))
    assert "ETH" in last["exits_due"]
    PartEx.share = 1.0
    r = go(tmp_path, ex, X.SAT + 2 * X.HOUR, eth=0.0)
    assert r["trigger"] == "exit retry" and not ex.pos.get("ETH")


def test_a_fill_short_only_by_the_venues_rounding_is_not_a_part_fill():
    rec = {"orders": [{"coin": "A", "reduce_only": True, "qty": 10.0}, {"coin": "B", "reduce_only": True, "qty": 10.0},
                      {"coin": "C", "reduce_only": False, "qty": 10.0}],
           "fills": [{"ok": True, "filled_qty": 9.95}, {"ok": True, "filled_qty": 6.0}, {"ok": True, "filled_qty": 1.0}]}
    assert s.reduce_skips(rec) == {"B"}                                            # C opens: a part-filled opening is PARTIAL's business


def go2(tmp_path, ex, now, btc, eth, force=False):
    t = tmp_path / "targets.json"
    t.write_text(json.dumps({**X.BASE, "binance_sleeve_perps": {"BTC": btc, "ETH": eth}}), encoding="utf-8")
    kw = {"state": tmp_path / "stack_c", "targets_path": t, "extras": lambda n: ({"xyz:AAA": 0.1}, [])}
    if force:
        kw["force"] = True
    return tn.run_testnet("stack_c", kw, s.run, now=now, env=X.KEYS, post=X.fake_info(ex), exchange=ex, mids_fn=lambda: X.MIDS,
                          rates_fn=lambda: {c: 0.0 for c in X.MIDS})


def test_a_retry_pass_sends_the_due_reductions_and_nothing_else(tmp_path):
    """Review of 2026-11-18: exits_due re-ran the whole book every hour. A pass that runs only because a reduction is due now sends that
    reduction alone: every other leg is held where it is, the hedge is not touched, and the schedule's clock does not move."""
    ex = Ex()
    go2(tmp_path, ex, X.SAT, 0.1, -0.1)
    ex.books = {"ETH": [lv((M * 0.99, 50)), lv((M * 1.06, 5_000))]}
    go2(tmp_path, ex, X.SAT + X.HOUR, 0.1, 0.0, force=True)                        # ETH's close finds nothing
    t = tmp_path / "stack_c" / "testnet"
    traded = json.loads((t / "last_run.json").read_text(encoding="utf-8"))["last_traded"]
    btc = ex.pos["BTC"]
    r = go2(tmp_path, ex, X.SAT + 2 * X.HOUR, 0.3, 0.0)                            # BTC's target moved too, but nothing else is due
    assert r["trigger"] == "exit retry" and [(o["coin"], o["reduce_only"]) for o in r["orders"]] == [("ETH", True)]
    assert ex.pos["BTC"] == btc and r["status"] == "exited"
    last = json.loads((t / "last_run.json").read_text(encoding="utf-8"))
    assert last["last_traded"] == traded and last["exits_due"] == {"ETH": 2}
    ex.books = {}
    r = go2(tmp_path, ex, X.SAT + 3 * X.HOUR, 0.3, 0.0)
    assert [o["coin"] for o in r["orders"]] == ["ETH"] and not ex.pos.get("ETH") and ex.pos["BTC"] == btc
    assert json.loads((t / "last_run.json").read_text(encoding="utf-8"))["exits_due"] == {}


def test_a_reduction_due_two_hourly_passes_alerts_trims_included(tmp_path):
    d = tmp_path / "stack_c"
    t = d / "testnet"
    t.mkdir(parents=True)
    (t / tn.STATUS).write_text(json.dumps({"ran": X.SAT.isoformat(), "status": "ok"}), encoding="utf-8")
    (t / "last_run.json").write_text(json.dumps({"status": "exited", "exits_due": {"ETH": 2, "BTC": 1}}), encoding="utf-8")
    _, bad = hl_status.testnet_lines("stack_c", d, X.SAT)
    assert [b for b in bad if "reduction" in b] == ["stack_c testnet copy: the reduction of ETH has not filled in full for 2 hourly passes "
                                                    "(retried every hour, reductions only)"]


class Refuses(s.FundedPaperVenue):
    """A paper venue that will not close named coins, as a venue whose book or signer refuses."""
    name = "hyperliquid-mainnet"
    refuse: frozenset = frozenset()

    def submit(self, o):
        if o.coin in self.refuse:
            return E.Fill(o.coin, False, error="venue refused: no liquidity")
        return s.FundedPaperVenue.submit(self, o)


def test_any_venues_flatten_that_leaves_a_position_is_incomplete_but_dust_under_the_minimum_is_not(tmp_path):
    """Review of 2026-11-18: the honest status was testnet-only, so a mainnet flatten that left a position still read "flattened";
    and a leftover under the $10 minimum (SPX dust) made a testnet flatten read incomplete although nothing could close it."""
    from apex.live import hl_core_exec as hx
    state = tmp_path / "m"
    v = Refuses(state, lambda: {**X.MIDS, "SPX": 0.37}, lambda: {}, X.SAT)
    v.s["qty"], v.s["px"] = {"BTC": 1.0, "ETH": -5.0}, dict(X.MIDS)
    v.refuse = frozenset({"ETH"})
    (state / "FLATTEN").write_text("", encoding="utf-8")
    r = hx.cycle(v, hx.PaperSpot(state), {**X.BASE, "as_of": "2026-11-07"}, state, X.SAT)
    assert r["status"] == "flatten_incomplete" and r["unclosed"] == 1 and r["flatten_left"] == ["ETH"]
    v.refuse = frozenset({"SPX"})
    v.s["qty"], v.s["px"] = {"SPX": 1.0}, {**X.MIDS, "SPX": 0.37}                  # $0.37 left: under the minimum, not a failed flatten
    r = hx.cycle(v, hx.PaperSpot(state), {**X.BASE, "as_of": "2026-11-07"}, state, X.SAT + X.HOUR)
    assert r["status"] == "flattened" and "unclosed" not in r
