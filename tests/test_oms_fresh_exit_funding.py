"""The audit's top-15 #13 (docs/audit/AUDIT_REPORT.md, 2026-11-21), each behind its switch in apex/live/oms_switches.py:
M1, a mainnet order priced from a mid read at the pass's start; the kill switch's closes held to 0.5 % of the mid; the funding stop at 5x.
Each "on" test fails on the code before the fix; each "off" test holds that the switch off is the old behaviour. Fakes only, no network."""
from __future__ import annotations

import json

import pandas as pd
import pytest
import requests

from apex.desk.execution import MAX_SLIPPAGE, STALE_SKIP, Fill, Order, PaperVenue, is_venue_skip
from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.live import stack_exec as se
from tests import test_stack_exec as X
from tests.test_mainnet import ADDR, FakeEx, Resp, fake_post
from tests.test_stack_exec import _no_venue_meta  # noqa: F401  (autouse: no venue reads, no live lock)

NOW = pd.Timestamp("2026-11-21 09:00")


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from apex import hl_status
    monkeypatch.setattr(hl_status, "popup", lambda *a, **k: {})
    monkeypatch.setenv("APEX_RATELIMIT", "off")


# ------------------------------------------------------------------------------------------------ M1: a fresh mid for every mainnet order
class Mids:
    """allMids answers: each read gives the next book (the last one from then on), or raises when the book is an exception."""

    def __init__(self, *books):
        self.books, self.reads = list(books), 0

    def post(self, inner):
        def post(url, json=None, timeout=None):
            if json["type"] == "allMids" and not json.get("dex"):
                b = self.books[min(self.reads, len(self.books) - 1)]
                self.reads += 1
                if isinstance(b, Exception):
                    raise b
                return Resp({k: str(v) for k, v in b.items()})
            return inner(url, json=json, timeout=timeout)
        return post


def _venue(here, monkeypatch, *books):
    here.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(here)                                   # mainnet's state/ is relative: this test's own
    M._save(M.ARMED, {"at": "now"})
    feed = Mids(*books)
    ex = FakeEx()
    v = M.MainnetVenue(ex, ADDR, 5000.0, feed.post(fake_post(equity=1000.0)))
    clock = [0.0]
    v.clock = lambda: clock[0]
    v.mids()                                                  # the pass's first read, at t = 0
    return v, ex, feed, clock


def _sent(ex):
    sym, kind, side, amount, price, params = ex.sent[-1]
    return price, params["slippage"]


def test_m1_on_a_close_after_two_minutes_is_priced_from_a_new_read_not_the_pass_start(tmp_path, monkeypatch):
    """BTC 100,000 at the pass's first read, 97,000 when its close goes 112 s later (testnet loop.log: first_order_s 112.5). Before the fix
    the sell was an IOC at 100,000 less 0.5 % = 99,500, above every bid at 97,000: no fill. Now it is priced at 97,000."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, {"BTC": 97000.0})
    clock[0] = 112.0
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x1")).ok
    assert _sent(ex) == (97000.0, MAX_SLIPPAGE) and feed.reads == 2


def test_m1_the_executioners_own_cutoff_counts_from_execute_so_the_venue_check_is_what_catches_the_pass_start(tmp_path, monkeypatch):
    """PR #4's cutoff (Executioner(max_mid_age_s=...), cc991eb) starts its clock when execute() starts, not when the mids were read: the
    watch's read, the account reads and a trip's confirmation come first. With it on and FRESH_MID off, the close below still goes at the
    pass's first price, 112 s old; with FRESH_MID on it goes at the new one."""
    from apex.desk.execution import Executioner
    from apex.desk.risk import RiskDecision
    for on, want in ((False, 100000.0), (True, 97000.0)):
        monkeypatch.setattr(sw, "FRESH_MID", on)
        v, ex, feed, clock = _venue(tmp_path / str(on), monkeypatch, {"BTC": 100000.0}, {"BTC": 97000.0})
        monkeypatch.setattr(v, "real_account", lambda: (1000.0, {"BTC": 0.01}, 0.1))
        mids = v.mids()                                                 # the pass's first read, kept for the plan
        clock[0] = 112.0                                                # execute() starts here
        Executioner(v, band=0.0, min_notional=1.0, max_mid_age_s=sw.MID_MAX_AGE_S, clock=lambda: clock[0]).execute(
            RiskDecision(True, {"BTC": 0.0}, cycle_id="c"), 1000.0, {"BTC": 0.01}, mids)
        assert _sent(ex)[0] == want, on


def test_m1_on_a_young_mid_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, {"BTC": 97000.0})
    clock[0] = sw.MID_MAX_AGE_S
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x1")).ok
    assert _sent(ex)[0] == 100000.0 and feed.reads == 1


def test_m1_on_an_opening_keeps_the_price_band_against_the_mid_it_was_planned_at(tmp_path, monkeypatch):
    """The band's meaning: an opening never sent more than PRICE_BAND_BP from the decision's mid. Before the fix it was measured against
    the order's own (old) mid, so it could not see the move; now a 3 % jump since the read refuses it, and a small move goes at the new price."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, {"BTC": 103000.0}, {"BTC": 100200.0})
    clock[0] = 60.0
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x1"))
    assert not f.ok and "band" in f.error and not ex.sent
    clock[0] = 120.0
    assert v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x2")).ok
    assert _sent(ex)[0] == 100200.0


def test_m1_on_a_stale_feed_skips_openings_and_never_holds_a_close(tmp_path, monkeypatch):
    """The second read fails: an opening is a STALE_SKIP (not sent, not a failure, retried next pass), a close goes at the price it has,
    and the dead feed is not asked again for MID_MAX_AGE_S (one timeout, not one per order of a 50-leg flatten)."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, requests.ConnectionError("down"))
    clock[0] = 30.0
    f = v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x1"))
    assert not f.ok and f.error.startswith(STALE_SKIP) and is_venue_skip(f) and not ex.sent
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x2")).ok and _sent(ex)[0] == 100000.0
    assert feed.reads == 2 and v.mids() == {"BTC": 100000.0}          # the prices kept stay for the rest of the pass
    assert hx.did_its_job({"status": "traded", "fills": [{"ok": False, "error": f.error}], "hedge_gap": 0.0}) is False     # next hour tries again


def test_m1_on_a_hung_feed_costs_one_short_wait_not_one_per_close(tmp_path, monkeypatch):
    """Review round 1: the back-off was counted from before the read, so after info()'s 15 s timeout it had passed and every close of a
    flatten waited again. The re-read now has FRESH_READ_TIMEOUT_S and the back-off runs from the failure."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0})
    waits = []

    def hung(url, json=None, timeout=None):
        waits.append(timeout)
        clock[0] += timeout                                             # the read hangs for its whole timeout
        raise requests.Timeout("hung")
    v._post = hung
    clock[0] = 30.0
    for k in range(4):
        assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, f"0x{k}")).ok
        clock[0] += 1.3
    assert waits == [sw.FRESH_READ_TIMEOUT_S] and [a[4] for a in ex.sent] == [100000.0] * 4


def test_m1_on_prices_forgotten_by_an_account_read_are_read_again_not_taken_as_young(tmp_path, monkeypatch):
    """Review round 3: real_account() forgets the prices when the held coins change but kept their read time, so for 10 s an opening went
    at its pass-start price."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, {"BTC": 103000.0}, {"BTC": 100400.0})
    clock[0] = 112.0
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x1")).ok and _sent(ex)[0] == 103000.0
    v._m = None                                                             # what real_account does on a new holding
    clock[0] = 115.0
    assert v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x2")).ok and _sent(ex)[0] == 100400.0 and feed.reads == 3


def test_m1_on_a_young_read_without_the_coin_holds_an_opening_and_lets_a_close_go(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FRESH_MID", True)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0})
    clock[0] = 3.0
    assert v.fresh(Order("ETH", 1, 1.0, False, 3000.0, "0x1"))[1].startswith(STALE_SKIP)
    close = Order("ETH", -1, 1.0, True, 3000.0, "0x2")
    assert v.fresh(close) == (close, "")


def test_m1_off_every_order_goes_at_its_planned_mid_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FRESH_MID", False)              # the OFF path (ships on since the owner's 2026-12-01 launch sign-off)
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0}, {"BTC": 97000.0})
    clock[0] = 112.0
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x1")).ok
    assert v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x2")).ok
    assert [a[4] for a in ex.sent] == [100000.0, 100000.0] and feed.reads == 1


# ------------------------------------------------------------------------------------------------ the kill switch's exit band
def test_exit_band_mainnet_sends_a_flatten_close_at_the_band_and_everything_else_at_half_a_percent(tmp_path, monkeypatch):
    v, ex, feed, clock = _venue(tmp_path, monkeypatch, {"BTC": 100000.0})
    assert v.exit_slippage is None
    v.exit_slippage = "0.02"
    assert v.submit(Order("BTC", -1, 0.01, True, 100000.0, "0x1")).ok and _sent(ex)[1] == "0.02"
    assert v.submit(Order("BTC", 1, 0.001, False, 100000.0, "0x2")).ok and _sent(ex)[1] == MAX_SLIPPAGE      # an opening never


class OneSidedBook(PaperVenue):
    """A market maker who pulled every bid within 1.5 % of the mid: a reduce-only sell fills only if its IOC limit (the mid less the
    slippage it is sent with, exit_slippage for a flatten's close as MainnetVenue sends it) reaches 98.5 % of the mid."""
    exit_slippage = None

    def submit(self, o: Order) -> Fill:
        slip = float(self.exit_slippage if o.reduce_only and self.exit_slippage else MAX_SLIPPAGE)
        if o.side < 0 and o.mid * (1 - slip) > o.mid * 0.985:
            return Fill(o.coin, False, error="Order could not immediately match against any resting orders")
        return super().submit(o)


def _flatten_passes(tmp_path, minutes):
    v = OneSidedBook(tmp_path, lambda: {"BTC": 100.0, "HYPE": 10.0}, equity=10_000.0, cost_bp=0.0)
    v.s["qty"], v.s["px"] = {"BTC": 30.0}, {"BTC": 100.0}
    spot = hx.PaperSpot(tmp_path, cost_bp=0.0)
    (tmp_path / "FLATTEN").write_text("owner", encoding="utf-8")       # the operator's FLATTEN, as stack_exec.run's watch found it
    out = []
    for m in minutes:
        now = NOW + pd.Timedelta(minutes=m)
        r = se.flatten_now(v, spot, tmp_path, now, "operator flatten", 10.0, se.LIMITS, se.MAX_DD, se.MAX_DAY_LOSS, limits_only=True)
        assert r["flatten"] and [o["coin"] for o in r["orders"]] == ["BTC"], r              # a close went every pass
        out.append((m, v.s["qty"].get("BTC", 0.0), json.loads((tmp_path / se.EXIT_BAND).read_text()) if (tmp_path / se.EXIT_BAND).exists() else None))
    return v, out


def test_exit_band_on_a_flatten_that_fills_nothing_in_15_minutes_widens_to_2_percent_and_gets_out(tmp_path, monkeypatch):
    """Before the fix nothing set the band, so every five-minute retry sent the same 0.5 % close into a book 1.5 % away, forever."""
    monkeypatch.setattr(sw, "EXIT_BAND", True)
    v, out = _flatten_passes(tmp_path, [0, 5, 10, 15])
    assert [q for _, q, _ in out[:3]] == [30.0, 30.0, 30.0]                # 0.5 %: nothing rests there
    assert out[3][1] == 0.0 and out[3][2]["step"] == 1 and out[3][2]["steps"][0]["slippage"] == "0.02"
    assert v.exit_slippage is None                                          # set for the flatten's own cycle only


def test_exit_band_on_steps_once_a_window_and_never_back(tmp_path):
    class Held:
        exit_slippage = None

        def __init__(self):
            self.gross = 1000.0

        def mids(self):
            return {"BTC": 1.0}

        def account(self):
            return 1000.0, {"BTC": self.gross}
    sw_on = pytest.MonkeyPatch()
    sw_on.setattr(sw, "EXIT_BAND", True)
    try:
        v, t = Held(), lambda m: NOW + pd.Timedelta(minutes=m)
        assert se.exit_band(v, tmp_path, t(0)) == "0.005"
        v.gross = 600.0                                                      # 40 % closed in the first window: under half
        assert se.exit_band(v, tmp_path, t(14)) == "0.005" and se.exit_band(v, tmp_path, t(15)) == "0.02"
        v.gross = 250.0                                                      # 58 % of the 600 closed: no step
        assert se.exit_band(v, tmp_path, t(30)) == "0.02"
        v.gross = 240.0
        assert se.exit_band(v, tmp_path, t(45)) == "0.05" and se.exit_band(v, tmp_path, t(90)) == "0.05"       # the last step is the cap
        v.gross = 0.0
        assert se.exit_band(v, tmp_path, t(120)) == "0.05"                  # never back while the flatten lasts
    finally:
        sw_on.undo()


def test_exit_band_on_a_fall_in_price_is_not_taken_for_closing(tmp_path, monkeypatch):
    """Review round 1: progress was the book's value at today's prices, so a 55 % fall with nothing filled read as more than half closed."""
    monkeypatch.setattr(sw, "EXIT_BAND", True)

    class Falling:
        exit_slippage = None
        px = 100.0

        def mids(self):
            return {"BTC": self.px}

        def account(self):
            return 1000.0, {"BTC": 10.0}
    v = Falling()
    assert se.exit_band(v, tmp_path, NOW) == "0.005"
    v.px = 45.0
    assert se.exit_band(v, tmp_path, NOW + pd.Timedelta(minutes=15)) == "0.02"


@pytest.mark.parametrize("body", [b"\x00" * 40, b"[1, 2]", b'{"since": "x", "step": 1, "window_at": "2026-11-21T09:00:00+00:00", '
                                  b'"window_qty": {"BTC": 30}, "window_px": {"BTC": 100}, "steps": {}}', b'{"step": 0}'])
def test_exit_band_on_a_damaged_record_never_stops_the_flatten_and_gives_the_widest_band(tmp_path, monkeypatch, body):
    """Review round 1: a torn file, a list, a dated window or a wrong shape raised out of flatten_now before any close went."""
    monkeypatch.setattr(sw, "EXIT_BAND", True)
    (tmp_path / se.EXIT_BAND).write_bytes(body)
    v, out = _flatten_passes(tmp_path, [0])
    assert out[0][1] == 0.0                                                 # closed into the 1.5 % book
    assert out[0][2]["step"] == len(sw.EXIT_BAND_STEPS) - 1                 # at the widest band


def test_exit_band_on_a_window_that_started_unpriced_restarts_and_then_steps(tmp_path, monkeypatch):
    """Review round 2: a first pass with no price for the held coin gave a window worth 0, which never stepped again."""
    monkeypatch.setattr(sw, "EXIT_BAND", True)

    class Unpriced:
        exit_slippage = None
        m = {}

        def mids(self):
            return self.m

        def account(self):
            return 1000.0, {"BTC": 10.0}
    v = Unpriced()
    assert se.exit_band(v, tmp_path, NOW) == "0.005"
    v.m = {"BTC": 100.0}
    assert se.exit_band(v, tmp_path, NOW + pd.Timedelta(minutes=5)) == "0.005"          # the window starts here, priced
    assert se.exit_band(v, tmp_path, NOW + pd.Timedelta(minutes=20)) == "0.02"


def test_m1_on_a_failed_builder_reread_never_passes_the_old_builder_price_off_as_fresh(tmp_path, monkeypatch):
    """Review round 2: a failed builder-dex re-read kept the 112 s-old xyz price and stamped it fresh."""
    monkeypatch.setattr(sw, "FRESH_MID", True)
    monkeypatch.chdir(tmp_path)
    M._save(M.ARMED, {"at": "now"})
    calls = {"dex": 0}

    def post(url, json=None, timeout=None):
        if json["type"] == "allMids" and json.get("dex"):
            calls["dex"] += 1
            if calls["dex"] > 1:
                raise requests.Timeout("builder dex down")
            return Resp({"xyz:CL": "60"})
        if json["type"] == "allMids":
            return Resp({"BTC": "100000"})
        return fake_post(equity=1000.0)(url, json=json, timeout=timeout)
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, post)
    monkeypatch.setattr(v, "_builder", lambda: {"xyz:CL"})
    clock = [0.0]
    v.clock = lambda: clock[0]
    assert v.mids()["xyz:CL"] == 60.0
    clock[0] = 112.0
    assert v.fresh(Order("xyz:CL", 1, 1.0, False, 60.0, "0x1"))[1].startswith(STALE_SKIP)
    close = Order("xyz:CL", -1, 1.0, True, 60.0, "0x2")
    assert v.fresh(close) == (close, "")                                                  # a close still goes
    assert v.fresh(Order("xyz:CL", 1, 1.0, False, 60.0, "0x3"))[1].startswith(STALE_SKIP)  # and the price stays stale
    assert v.mids() == {"BTC": 100000.0, "xyz:CL": 60.0}                                  # kept for the pass's other readers


def test_exit_band_on_mainnet_uses_the_positions_the_watch_read_with_no_second_account_read(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "EXIT_BAND", True)
    monkeypatch.chdir(tmp_path)
    reads = []
    inner = fake_post(equity=1000.0, positions={"BTC": 0.02})

    def post(url, json=None, timeout=None):
        reads.append(json["type"])
        return inner(url, json=json, timeout=timeout)
    v = M.MainnetVenue(FakeEx(), ADDR, 5000.0, post)
    v.account()                                                             # the watch's read
    n = reads.count("clearinghouseState")
    assert se.exit_band(v, tmp_path / "book", NOW) == "0.005" and reads.count("clearinghouseState") == n
    rec = json.loads((tmp_path / "book" / se.EXIT_BAND).read_text())
    assert rec["window_qty"] == {"BTC": 0.02} and rec["window_px"] == {"BTC": 100000.0}


def test_exit_band_the_first_pass_that_is_not_a_flatten_clears_the_record(tmp_path):
    (tmp_path / se.EXIT_BAND).write_text(json.dumps({"since": NOW.isoformat(), "step": 2}))
    X.Setup(tmp_path).go(pd.Timestamp("2026-11-08 09:00"))
    assert not (tmp_path / se.EXIT_BAND).exists()


def test_exit_band_off_a_flatten_sends_its_closes_at_half_a_percent_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "EXIT_BAND", False)                           # the OFF path (ships on since 2026-12-01)
    v, out = _flatten_passes(tmp_path, [0, 15, 30, 60])
    assert [q for _, q, _ in out] == [30.0] * 4 and all(r is None for _, _, r in out)


# ------------------------------------------------------------------------------------------------ the funding stop at the carry's leverage
T0 = pd.Timestamp("2026-11-08 09:00")
HOUR = pd.Timedelta(hours=1)
AT_5X = (lambda now: (5.0, "carry at 5.0x"))


def _five_x_book(tmp_path, rate):
    """The book built at 1x, then run with its carry lever at 5x (the testnet's CORE_CARRY_MULT). The order gate keeps the 5x adds out on this
    small fake book (40 % an order, audit E06); the funding stop runs before them on what is held, with this pass's lever."""
    u = X.Setup(tmp_path)
    u.go(T0)
    assert u.qty()["ETH"] < 0
    u.rate = rate                                                           # shorts pay a negative rate
    r1, _ = u.go(T0 + HOUR, carry_scale=AT_5X)
    r2, _ = u.go(T0 + 2 * HOUR, carry_scale=AT_5X)
    return u, r1, r2


def test_funding_stop_on_at_5x_0_05_percent_an_hour_against_is_cut(tmp_path, monkeypatch):
    """0.05 %/h against a 5x leg drains what 0.25 %/h does at 1x; the 0.1 %/h stop chosen on a 1x book never saw it (audit section 5: 19.3 %
    in a week at 5x, no stop firing). With the threshold over the multiplier, 0.02 %/h at 5x, two prints cut it."""
    monkeypatch.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", True)
    u, _, r2 = _five_x_book(tmp_path, -0.0005)
    assert r2["trigger"] == "funding stop: ETH at -0.05 %/h" and "ETH" not in u.qty()
    rec = json.loads((tmp_path / se.FUNDING_STOP).read_text(encoding="utf-8"))
    assert rec["rate"] == pytest.approx(0.0002) and rec["release"] == pytest.approx(0.0001)


def test_funding_stop_on_the_fast_watch_uses_the_threshold_the_hourly_pass_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", True)
    se.funding_stop_update(tmp_path, T0, {"ETH": -1.0}, {"ETH": -0.0003}, rate=se.funding_stop_rate(5.0))     # the hourly pass at 5x
    stopped, new = se.funding_stop_update(tmp_path, T0 + HOUR, {"ETH": -1.0}, {"ETH": -0.0003})               # the fast watch: no rate
    assert new == ["ETH"]
    monkeypatch.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", False)
    assert se.funding_stop_update(tmp_path / "off", T0, {"ETH": -1.0}, {"ETH": -0.0003})[1] == []


def test_funding_stop_on_a_failed_carry_scale_keeps_the_threshold_last_recorded(tmp_path, monkeypatch):
    """Review round 1: a carry hook that raised read as 1x, and the threshold sprang back to 0.1 %/h while the 5x legs were still held."""
    monkeypatch.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", True)
    u = X.Setup(tmp_path)
    u.go(T0)
    u.rate = -0.0005

    def broken(now):
        raise RuntimeError("allocation unreadable")
    u.go(T0 + HOUR, carry_scale=AT_5X)                                     # 5x recorded: 0.02 %/h
    r, _ = u.go(T0 + 2 * HOUR, carry_scale=broken)
    assert r["trigger"] == "funding stop: ETH at -0.05 %/h"


def test_funding_stop_rate_is_the_rule_over_the_multiplier_and_never_looser():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", True)
        assert se.funding_stop_rate(5.0) == pytest.approx(0.0002) and se.funding_stop_rate(3.0) == pytest.approx(0.001 / 3)
        assert se.funding_stop_rate(0.5) == se.FUNDING_STOP_RATE and se.funding_stop_rate(float("nan")) == se.FUNDING_STOP_RATE
        assert se.funding_stop_rate(None) is None
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", False)
        assert se.funding_stop_rate(5.0) is None                            # off


def test_funding_stop_off_at_5x_0_05_percent_is_held_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "FUNDING_STOP_BY_LEVERAGE", False)            # the OFF path (ships on since 2026-12-01)
    u, _, r2 = _five_x_book(tmp_path, -0.0005)
    assert "funding stop" not in str(r2.get("trigger")) and u.qty()["ETH"] < 0
    assert json.loads((tmp_path / se.FUNDING_STOP).read_text(encoding="utf-8"))["rate"] == se.FUNDING_STOP_RATE
