"""The study of the full-rate recording (apex.fullrate_study): the gap arithmetic on small arrays, then whole recordings written by the recorder's own Store."""
import calendar
import gzip

import numpy as np
import pytest

from apex import fullrate as fr
from apex import fullrate_study as fs

T0 = calendar.timegm((2026, 11, 17, 10, 0, 0)) * 1000         # ms
NAN = float("nan")
US = fs.US


@pytest.fixture(autouse=True)
def own_log(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, "LOG", tmp_path / "logs" / "fullrate.log")


def a(*x):
    return np.array(x, dtype=float)


def t(*x):
    return np.array(x, dtype=np.int64)


def test_the_cost_of_a_round_trip_is_four_taker_fills_and_one_priority_fee():
    assert fs.Params().cost_bp == pytest.approx(19.0)                               # 2 x (4.5 + 5)
    assert fs.Params(binance_taker_bp=4.5, priority_bp=8).cost_bp == pytest.approx(26.0)
    assert fs.Params().delays_ms == (5.0, 50.0, 126.0, 250.0) and fs.Params().block_ms == 70.0


def test_a_quote_stands_until_the_next_one_and_is_unknown_before_the_first():
    out = fs.step(t(10, 20, 30), a(1, 2, 3), t(5, 10, 19, 20, 99))
    assert np.isnan(out[0]) and list(out[1:]) == [1, 1, 2, 3]
    assert np.isnan(fs.step(t(), a(), t(1, 2))).all()


def test_one_sided_and_crossed_books_are_not_quotes():
    bid, ask = fs.usable(a(100, NAN, 100, 101, 0), a(101, 101, NAN, 100, 5))
    assert list(np.isnan(bid)) == [False, True, True, True, True] and list(np.isnan(ask)) == [False, True, True, True, True]


def test_the_gap_is_between_prices_that_can_be_hit_in_each_direction():
    hl = (t(0), a(100.00), a(100.02))
    bn = (t(0, 10), a(100.00, 100.52), a(100.01, 100.53))
    times, x_long, x_short = fs.gaps(hl, bn)
    assert list(times) == [0, 10]
    assert x_long[1] == pytest.approx((100.52 / 100.02 - 1) * 1e4)                  # buy Hyperliquid's ask, sell Binance's bid
    assert x_short[1] == pytest.approx((100.00 / 100.53 - 1) * 1e4)                 # sell Hyperliquid's bid, buy Binance's ask
    assert x_long[0] + x_short[0] < 0                                               # with nothing to capture a round trip pays both spreads


def test_the_baseline_is_a_trailing_median_that_never_looks_ahead():
    times = np.arange(0, 20 * US, US // 2, dtype=np.int64)
    x = np.where(times < 12 * US, -1.0, 30.0)
    base = fs.baseline(times, x, 6)
    assert np.isnan(base[times < 3 * US]).all()                                     # half the window must be there first
    assert (base[(times >= 4 * US) & (times < 12 * US)] == -1.0).all()
    assert base[times == 12 * US][0] == -1.0 and base[times == 13 * US][0] == -1.0  # a jump moves the median only once it fills half the window
    assert base[times == 14 * US][0] == 14.5
    assert base[-1] == 30.0
    later = x.copy()
    later[times >= 10 * US] = 999.0
    assert np.array_equal(fs.baseline(times, later, 6)[times < 10 * US], base[times < 10 * US], equal_nan=True)


def test_a_standing_basis_is_not_a_gap_but_a_jump_over_it_is():
    """Hyperliquid 10 bp under Binance for the whole sample: nothing to capture. A further 40 bp move on Binance is."""
    times = np.arange(0, 30 * US, US // 10, dtype=np.int64)
    x_long = np.full(len(times), 10.0)
    x_short = np.full(len(times), -10.3)
    x_long[(times >= 20 * US) & (times < 20 * US + 300_000)] = 50.0
    x_short[(times >= 20 * US) & (times < 20 * US + 300_000)] = -50.3
    net_long, net_short = fs.net_gaps(times, x_long, x_short, 19.0, 10)
    quiet = times == 15 * US
    assert net_long[quiet][0] == pytest.approx(10.0 - 10.3 - 19.0) and net_short[quiet][0] == pytest.approx(-10.3 + 10.0 - 19.0)
    during = times == 20 * US + 100_000
    assert net_long[during][0] == pytest.approx(50.0 - 10.3 - 19.0) and net_short[during][0] < 0
    known_s, above_s = fs.exposure(times, net_long, net_short, 0, fs.FAR)
    assert above_s == pytest.approx(0.3) and known_s == pytest.approx(29.9 - 5.0)   # the first five seconds have no baseline yet


def test_with_no_basis_window_the_raw_gap_is_set_against_the_cost_and_a_standing_basis_counts():
    times = np.arange(0, 30 * US, US // 10, dtype=np.int64)
    x_long, x_short = np.full(len(times), 25.0), np.full(len(times), -25.3)
    x_long[:3] = NAN
    net_long, net_short = fs.net_gaps(times, x_long, x_short, 19.0, 0)
    assert np.isnan(net_long[:3]).all() and net_long[3] == pytest.approx(6.0) and net_short[3] == pytest.approx(-44.3)
    assert fs.net_gaps(times, x_long, x_short, 19.0, 10)[0][-1] == pytest.approx(25.0 - 25.3 - 19.0)   # with the window, the same basis is no gap


def test_gaps_are_counted_by_where_they_start_and_a_broken_feed_cuts_one_short():
    times = t(0, 10, 20, 30, 40, 50, 60, 70)
    net = a(-1, 2, 3, -1, 5, NAN, 4, 4)
    starts, lengths, cut = fs.episodes(times, net, 0, fs.FAR)
    assert list(starts) == [10, 40, 60] and list(lengths) == [20, 10, 10]
    assert list(cut) == [False, True, True]                                         # one ended in unknown quotes, one was still open when the data ended
    starts, lengths, cut = fs.episodes(times, net, 15, 60)
    assert list(starts) == [40]                                                     # the hour that holds the start counts it, no other
    assert all(len(x) == 0 for x in fs.episodes(t(), a(), 0, fs.FAR))


def test_still_there_is_the_gap_at_the_moment_of_arrival_or_not_judged():
    times = t(0, 100, 200, 300, 400)
    net = a(5, 5, -1, NAN, 5)
    starts = t(0, 0, 0, 0, 400)
    for delay, yes, judged in ((50, True, True), (199, True, True), (200, False, True), (350, False, False)):
        got = fs.still_there(times, net, t(0), delay)
        assert (bool(got[0][0]), bool(got[1][0])) == (yes, judged), delay
    assert not fs.still_there(times, net, t(400), 1)[1][0]                          # the data ends before the order arrives
    assert len(fs.still_there(times, net, starts, 50)[0]) == 5


def test_a_break_in_the_feed_makes_the_quote_unknown_from_the_last_one_before_it_until_the_markets_next():
    q = (t(100, 500, 900), a(1, 2, 3), a(1.1, 2.1, 3.1))
    venue_t = t(100, 300, 500, 900)                                                 # another market on the same socket ticked at 300
    times, bid, ask = fs.blank(q, venue_t, t(450))
    assert list(times) == [100, 301, 500, 900]
    assert list(np.isnan(bid)) == [False, True, False, False] and list(np.isnan(ask)) == [False, True, False, False]
    assert fs.step(times, bid, t(300))[0] == 1 and np.isnan(fs.step(times, bid, t(301, 499))).all() and fs.step(times, bid, t(500))[0] == 2
    assert fs.blank(q, venue_t, t()) is q
    times, bid, _ = fs.blank(q, venue_t, t(50))                                     # a connect before anything was recorded
    assert list(times) == [50, 100, 500, 900] and np.isnan(bid[0]) and bid[1] == 1


def test_a_damaged_end_is_dropped_and_counted_and_every_whole_member_is_read(tmp_path):
    whole = gzip.compress(b"a,b\r\n1,2\r\n") + gzip.compress(b"3,4\r\n")
    p = tmp_path / "x.csv.gz"
    p.write_bytes(whole)
    assert fs.read_gz(p) == (b"a,b\r\n1,2\r\n3,4\r\n", False)
    p.write_bytes(whole + gzip.compress(b"5,6\r\n" * 50)[:-9])                      # the power went mid-write
    assert fs.read_gz(p) == (b"a,b\r\n1,2\r\n3,4\r\n", True)
    p.write_bytes(whole + b"\x00" * 64)
    assert fs.read_gz(p) == (b"a,b\r\n1,2\r\n3,4\r\n", True)


class Tape:
    """Writes a recording the way the recorder does, with every stamp under the test's control."""

    def __init__(self, root, wall_ms=lambda ms: ms, exch_ms=None):
        self.store = fr.Store(root)
        self.wall, self.exch = wall_ms, exch_ms or {"hl": lambda ms: ms - 60, "binance": lambda ms: ms - 55}

    def bbo(self, venue, ms, bid, ask, coin="BTC"):
        """`ms` is the true receive time; the steady clock follows it, the wall clock and the exchanges' clocks may not."""
        exch = self.exch[venue](ms)
        self.store.add(venue, "bbo", [self.wall(ms), ms * 1000, exch, "" if venue == "hl" else exch + 2, coin, bid, "1", ask, "1", ""])

    def conn(self, venue, ms, event):
        self.store.add(venue, "conn", [self.wall(ms), ms * 1000, "bbo trades", event, ""])

    def done(self):
        assert self.store.write(self.store.take())[1] == 0


def lead_lag(tape, start_ms, jump_s=30.0, follow_ms=200, seconds=60, hl_quiet=(), coin="BTC"):
    """Both venues at 100.00/100.01. Binance ticks every 100 ms; at jump_s it moves up 40 bp, and Hyperliquid follows follow_ms later."""
    jump = start_ms + int(jump_s * 1000)
    for i in range(seconds * 10 + 1):
        ms = start_ms + i * 100
        tape.bbo("binance", ms, *(("100.40", "100.41") if ms >= jump else ("100.00", "100.01")), coin=coin)
    for i in range(seconds + 1):
        ms = start_ms + i * 1000
        if not any(lo <= ms < hi for lo, hi in hl_quiet):
            tape.bbo("hl", ms, *(("100.40", "100.41") if ms >= jump + follow_ms else ("100.00", "100.01")), coin=coin)
    if not any(lo <= jump + follow_ms < hi for lo, hi in hl_quiet):
        tape.bbo("hl", jump + follow_ms, "100.40", "100.41", coin=coin)


P = fs.Params(basis_s=10)


def one_gap(res, coin="BTC"):
    tally = res.tallies[coin]
    lengths = np.concatenate(tally.lengths)
    return tally, lengths


def test_a_200_ms_lead_is_one_gap_that_outlives_bali_but_not_a_quarter_second(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.done()
    res = fs.study(tmp_path, P)
    tally, lengths = one_gap(res)
    assert list(lengths) == [200_000] and tally.cut == 0
    assert tally.above_s == pytest.approx(0.2) and tally.known_s == pytest.approx(55.0, abs=0.2)   # the first five seconds have no baseline
    assert tally.judged == {5.0: 1, 50.0: 1, 126.0: 1, 250.0: 1}
    assert tally.still == {5.0: 1, 50.0: 1, 126.0: 1, 250.0: 0}                     # 126 + 70 = 196 ms: just inside; 250 + 70 is not
    assert (res.hours, res.rows, res.damaged) == (1, 601 + 62, 0)
    text = fs.report(res)
    row = [c.strip() for c in next(line for line in text.splitlines() if line.startswith("| BTC")).split("|")[1:-1]]
    assert row[2:8] == ["0.3636 %", "1", f"{1 / (tally.known_s / 86400):,.1f}", "200 ms", "200 ms", "0"]
    assert row[8:] == ["100.0 % of 1", "100.0 % of 1", "100.0 % of 1", "0.0 % of 1"]


def test_a_longer_block_is_a_longer_wait_for_the_same_gap(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.done()
    assert fs.study(tmp_path, fs.Params(basis_s=10, block_ms=80)).tallies["BTC"].still[126.0] == 0     # 206 ms: the maker has gone
    assert fs.study(tmp_path, fs.Params(basis_s=10, block_ms=0)).tallies["BTC"].still[126.0] == 1


def test_a_gap_smaller_than_the_fees_is_not_counted(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.done()
    tally, lengths = one_gap(fs.study(tmp_path, fs.Params(basis_s=10, binance_taker_bp=5, priority_bp=20)))   # 39 bp: a 39 bp move no longer clears it
    assert len(lengths) == 0 and tally.above_s == 0 and tally.known_s > 50


def test_only_the_recorders_steady_clock_orders_the_two_venues(tmp_path):
    """The same market, recorded three ways: honest clocks; a wall clock stepped back 20 seconds in mid-recording; the two exchanges'
    own clocks 5 seconds apart in the direction that would turn the lead into a lag. The measurement does not move."""
    def tally(name, **kw):
        tape = Tape(tmp_path / name, **kw)
        lead_lag(tape, T0)
        tape.done()
        got, lengths = one_gap(fs.study(tmp_path / name, P))
        return list(lengths), got.still, round(got.above_s, 6), round(got.known_s, 6)

    honest = tally("honest")
    assert honest[0] == [200_000]
    assert tally("stepped", wall_ms=lambda ms: ms - 20_000 if ms >= T0 + 29_000 else ms + 60_000) == honest
    assert tally("skewed", exch_ms={"hl": lambda ms: ms - 5_000, "binance": lambda ms: ms + 5_000}) == honest


def test_a_hyperliquid_quote_left_standing_over_a_dead_socket_is_not_a_gap(tmp_path):
    """Hyperliquid's socket is down from second 29 to 31 while Binance moves. Without the conn row the old quote looks like a 1-second gap."""
    quiet = [(T0 + 29_500, T0 + 31_000)]
    plain = Tape(tmp_path / "unmarked")
    lead_lag(plain, T0, hl_quiet=quiet)
    plain.done()
    assert list(one_gap(fs.study(tmp_path / "unmarked", P))[1]) == [1_000_000]
    marked = Tape(tmp_path / "marked")
    lead_lag(marked, T0, hl_quiet=quiet)
    marked.conn("hl", T0 + 30_800, "connect")
    marked.done()
    tally, lengths = one_gap(fs.study(tmp_path / "marked", P))
    assert len(lengths) == 0 and tally.above_s == 0
    assert tally.known_s == pytest.approx(55.0 - 2.0, abs=0.2)                      # unknown from the last quote before the break (29 s) to the next (31 s)


def test_a_break_on_the_trades_socket_does_not_blank_the_quotes(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.store.add("binance", "conn", [T0 + 30_050, (T0 + 30_050) * 1000, "trades", "connect", "market"])
    tape.done()
    assert list(one_gap(fs.study(tmp_path, P))[1]) == [200_000]


def test_a_gap_across_the_hour_is_counted_once_and_followed_into_the_next_file(tmp_path):
    tape = Tape(tmp_path)
    start = T0 + 3_600_000 - 30_050                                                 # the jump lands 50 ms before 11:00, the follow 150 ms after
    lead_lag(tape, start, seconds=90)
    tape.done()
    assert sorted(p.name for p in (tmp_path / "hl" / "2026-11-17").iterdir()) == ["bbo-10.csv.gz", "bbo-11.csv.gz"]
    res = fs.study(tmp_path, P)
    tally, lengths = one_gap(res)
    assert list(lengths) == [200_000] and tally.cut == 0 and res.hours == 2
    assert tally.still == {5.0: 1, 50.0: 1, 126.0: 1, 250.0: 0}
    assert tally.known_s == pytest.approx(85.9, abs=0.01) and tally.above_s == pytest.approx(0.2)  # 90 s less 4.1 s of baseline warm-up: nothing lost or counted twice at the join
    assert res.first == "2026-11-17 10:00" and res.last == "2026-11-17 11:59"


def test_each_market_is_measured_on_its_own_and_days_can_be_limited(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0, coin="BTC")
    lead_lag(tape, T0, coin="DOGE", follow_ms=20)                                   # gone before anyone could act
    lead_lag(tape, T0 - 86_400_000, coin="ETH")
    tape.done()
    res = fs.study(tmp_path, P)
    assert sorted(res.tallies) == ["BTC", "DOGE", "ETH"]
    assert res.tallies["DOGE"].still == {5.0: 0, 50.0: 0, 126.0: 0, 250.0: 0} and list(one_gap(res, "DOGE")[1]) == [20_000]
    assert sorted(fs.study(tmp_path, P, days=1).tallies) == ["BTC", "DOGE"]


def test_the_report_marks_delays_no_order_from_the_recorders_site_can_reach_and_says_what_it_cannot_show(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.done()
    bali = fs.report(fs.study(tmp_path, P))
    head = next(line for line in bali.splitlines() if line.startswith("| Market"))
    assert "Still there, 5 ms* |" in head and "Still there, 50 ms* |" in head and "Still there, 126 ms |" in head and "Still there, 250 ms |" in head
    assert "Faster than this recorder's own round trip to Hyperliquid (126 ms)" in bali and "only in a recording made in Tokyo" in bali
    assert "A measurement, not a strategy" in bali and "cannot show that an order would have filled" in bali
    assert "an assumption: cancels run before takers inside a block" in bali
    assert "| hl | block time | 60 ms | 60 ms | 60 ms |" in bali and "| binance | transaction time | 55 ms | 55 ms | 55 ms |" in bali
    tokyo = fs.report(fs.study(tmp_path, fs.Params(basis_s=10, rtt_ms=5)))
    assert "ms*" not in tokyo and "Faster than this recorder" not in tokyo


def test_nothing_recorded_says_so_and_the_command_writes_the_report(tmp_path, capsys):
    assert fs.main(["--root", str(tmp_path / "empty")]) == 0
    assert "Nothing to measure yet" in capsys.readouterr().out
    tape = Tape(tmp_path / "data")
    lead_lag(tape, T0)
    tape.done()
    out = tmp_path / "reports" / "study.md"
    assert fs.main(["--root", str(tmp_path / "data"), "--basis-s", "10", "--binance-taker-bp", "4.5", "--delays-ms", "5,126", "--rtt-ms", "5", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "Cost of a round trip: 18 bp" in text and "Still there, 126 ms |" in text and "50 ms" not in text
    assert text.strip() == capsys.readouterr().out.strip()


def test_a_file_cut_off_by_a_power_loss_is_read_up_to_the_damage(tmp_path):
    tape = Tape(tmp_path)
    lead_lag(tape, T0)
    tape.done()
    path = tmp_path / "binance" / "2026-11-17" / "bbo-10.csv.gz"
    path.write_bytes(path.read_bytes() + gzip.compress(b"garbage,row\r\n" * 40)[:-12])
    res = fs.study(tmp_path, P)
    assert res.damaged == 1 and list(one_gap(res)[1]) == [200_000]
    assert "1 files had a damaged end" in fs.report(res)
