"""The testnet gap's measurement: fills from their own time, the window's own edges, a closed split, funding read or marked unavailable,
and recorded marks used when a cycle has them. Offline: every price, rate and funding row comes from the fixtures below."""
import json

import numpy as np
import pandas as pd
import pytest
import requests

from apex.live import testnet_gap as tg

H0 = pd.Timestamp("2026-11-09 05:00")
EQ_T, EQ_P = 1000.0, 10000.0
RATE = 1e-4


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access in offline gap test")
    monkeypatch.setattr(requests.Session, "request", refuse)


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def h(t):
    return (pd.Timestamp(t) - H0) / pd.Timedelta(hours=1)


def price(url, coin, t):
    """Mainnet AAA rises a dollar an hour from 100; testnet AAA sits a dollar over it; CCC falls a dollar an hour from 50."""
    x = h(t)
    base = {"AAA": 100 + x, "CCC": 50 - x, "HYPE": 40.0}[coin]
    return base + (1.0 if url == tg.TESTNET and coin == "AAA" else 0.0)


def closes(coins, begin, stop, url):
    idx = pd.date_range(begin, stop, freq="h")
    return pd.DataFrame({c: [price(url, c, t) for t in idx] for c in coins}, index=idx)


def minutes(asked):
    def f(wants, url):
        asked.append((url, {c: sorted(v) for c, v in wants.items()}))
        return {c: {t: price(url, c, t) for t in v} for c, v in wants.items()}
    return f


def rates(coins, start, stop, url):
    idx = pd.date_range(start.ceil("h"), stop.floor("h"), freq="h")
    return {c: pd.Series(RATE, index=idx) for c in coins}


S = pd.Timestamp("2026-11-09 05:20")              # the first cycle after the deposit
E = pd.Timestamp("2026-11-09 08:20")
F2 = pd.Timestamp("2026-11-09 06:20:30")          # a real fill inside the hour
SH = pd.Timestamp("2026-11-09 05:20:20")          # a shadow fill just after the first cycle
FEE = 0.02


def account_rows(szi_ok=True):
    """The account's funding: on 1 unit at 06:00, 1.5 at 07:00 and 08:00."""
    out = []
    for t, q, usdc in (("06:00", 1.0, -0.01), ("07:00", 1.5, -0.02), ("08:00", 1.5, -0.02)):
        out.append({"time": int(pd.Timestamp(f"2026-11-09 {t}").tz_localize("UTC").timestamp() * 1000),
                    "delta": {"type": "funding", "coin": "AAA", "usdc": str(usdc), "szi": str(q if szi_ok else q + 3), "fundingRate": "0.0001"}})
    return out


def book_dollars(funding_real=-0.05):
    """The testnet book's dollar gain over [S, E], worked by hand from the prices above."""
    pt = lambda t: price(tg.TESTNET, "AAA", t)
    pm = lambda c, t: price(tg.MAINNET, c, t)
    real = 1.0 * (pt(E) - pt(S)) + 0.5 * (pt(E) - 102.1) - FEE + funding_real
    shadow = -2 * (pm("CCC", E) - 49.6) - 2 * 49.6 * tg.PAPER_BP * 1e-4 + 2 * (49 + 48 + 47) * RATE
    return real + shadow


def world(tmp_path, marks=None, equity_dollars=None):
    state = tmp_path / "stack_max"
    end_eq = EQ_T + (book_dollars() if equity_dollars is None else equity_dollars)
    t_j = [{"cycle": "c0", "ran": "2026-11-09T05:00:00", "equity": 700.0},          # before the deposit: left out
           {"cycle": "c1", "ran": S.isoformat(), "equity": EQ_T},
           {"cycle": "c2", "ran": "2026-11-09T06:20:00", "equity": EQ_T + 2},
           {"cycle": "c3", "ran": "2026-11-09T07:20:00", "equity": EQ_T + 5},
           {"cycle": "c4", "ran": E.isoformat(), "equity": end_eq}]
    for j in t_j:
        if marks and j["cycle"] in marks:
            j["marks"] = marks[j["cycle"]]
    write_lines(state / "testnet" / "journal.jsonl", t_j)
    write_lines(state / "journal.jsonl", [
        {"cycle": "p0", "ran": "2026-11-09T04:00:00", "equity": EQ_P,
         "orders": [{"coin": "AAA", "side": 1}, {"coin": "CCC", "side": -1}],
         "fills": [{"coin": "AAA", "ok": True, "filled_qty": 10, "avg_px": 99.0}, {"coin": "CCC", "ok": True, "filled_qty": 20, "avg_px": 51.0}]}])
    write_lines(state / "testnet_fills.jsonl", [
        {"t": "2026-11-09T05:00:30+00:00", "coin": "AAA", "kind": "perp", "side": 1, "filled": 1.0, "avg_px": 101.05, "mid": 101.0, "fee": 0.01, "ok": True},
        {"t": F2.isoformat() + "+00:00", "coin": "AAA", "kind": "perp", "side": 1, "filled": 0.5, "avg_px": 102.1, "mid": 102.0, "fee": FEE, "ok": True}])
    write_lines(state / "testnet" / "shadow_fills.jsonl", [
        {"t": SH.isoformat() + "+00:00", "coin": "CCC", "kind": "shadow", "side": -1, "filled": 2.0, "avg_px": 49.6, "mid": 49.6, "ok": True}])
    return state


def run(tmp_path, asked=None, **kw):
    asked = [] if asked is None else asked
    kw.setdefault("user_funding", lambda address, start, end: account_rows())
    kw.setdefault("address", "0x" + "1" * 40)
    return tg.gap("stack_max", tmp_path, closes, minutes=minutes(asked), rates=rates, **kw)


def test_fill_inside_the_hour_is_valued_from_its_own_time():
    grid = pd.DatetimeIndex([S, pd.Timestamp("2026-11-09 06:00"), pd.Timestamp("2026-11-09 07:00"), E])
    px = pd.DataFrame({"AAA": [100.0, 110.0, 120.0, 125.0]}, index=grid)
    fills = pd.DataFrame({"t": [S - pd.Timedelta(hours=1), pd.Timestamp("2026-11-09 05:40"), E + pd.Timedelta(minutes=1)],
                          "coin": "AAA", "qty": [2.0, 1.0, 5.0], "px": [90.0, 104.0, 1.0]})
    got, missing = tg.leg_pnl(fills, px, S, E)
    # 2 held from the start earn 125 - 100; the fill at 05:40 earns from its own 104, not from 06:00's 110; the late fill is outside
    assert got["AAA"] == pytest.approx(2 * 25 + 1 * (125 - 104))
    assert missing == 0


def test_window_edges_are_the_journal_cycles(tmp_path):
    world(tmp_path)
    asked = []
    g = run(tmp_path, asked)
    assert g["from"] == str(S) and g["to"] == str(E) and g["opening_cycles_skipped"] == 1
    # the paper book held 10 AAA and -20 CCC throughout: priced at 05:20 and 08:20 themselves, not at 05:00 and 09:00
    assert g["paper_price_gain_modelled"] == pytest.approx((10 * 3 + 20 * 3) / EQ_P)
    main = dict(asked)[tg.MAINNET]
    assert S in main["AAA"] and E in main["AAA"] and F2 in main["AAA"]       # the edges and the real fill's own minute
    assert dict(asked)[tg.TESTNET] == {"AAA": [S, E]}


def test_split_is_closed_and_rest_is_small_when_the_model_sees_everything(tmp_path):
    world(tmp_path)
    g = run(tmp_path)
    p = g["parts"]
    assert sum(p.values()) == pytest.approx(g["gap_to_paper"], abs=1e-12)
    assert g["testnet_return"] == pytest.approx(book_dollars() / EQ_T)
    assert abs(p["rest"]) < 1e-9
    pm = lambda t: price(tg.MAINNET, "AAA", t)
    pt = lambda t: price(tg.TESTNET, "AAA", t)
    at_test = 1.0 * (pt(E) - pt(S)) + 0.5 * (pt(E) - 102.0)
    at_main = 1.0 * (pm(E) - pm(S)) + 0.5 * (pm(E) - pm(F2))
    assert p["testnet_prices"] == pytest.approx((at_test - at_main) / EQ_T)
    assert p["slippage"] == pytest.approx(-0.5 * 0.1 / EQ_T)
    assert p["fees"] == pytest.approx(-FEE / EQ_T)                         # the fill before the window is not this window's cost
    paper_funding = -10 * (101 + 102 + 103) * RATE + 20 * (49 + 48 + 47) * RATE
    assert g["paper_parts"]["funding"] == pytest.approx(paper_funding / EQ_P)
    assert g["paper_return_modelled"] == pytest.approx((90 + paper_funding) / EQ_P)
    assert p["funding_tracking"] == pytest.approx(2 * (49 + 48 + 47) * RATE / EQ_T - paper_funding / EQ_P)
    assert p["paper_costs"] == pytest.approx(-2 * 49.6 * tg.PAPER_BP * 1e-4 / EQ_T)
    assert "rest" in " ".join(tg.lines(g)) and "same span" in tg.status_line("stack_max", tmp_path)


def test_funding_present_from_the_account(tmp_path):
    world(tmp_path)
    g = run(tmp_path)
    assert g["parts"]["funding_testnet"] == pytest.approx(-0.05 / EQ_T)
    assert "userFunding" in g["funding_source"] and "3/3 rows match" in g["funding_source"]
    assert "0x" not in json.dumps(g)                                       # the address is not written into the report
    assert g["funding_testnet_at_mainnet_rates"] == pytest.approx(-(101 + 1.5 * 102 + 1.5 * 103) * RATE / EQ_T)


def test_funding_from_the_runners_log_needs_no_read(tmp_path):
    state = world(tmp_path)
    write_lines(state / "testnet" / tg.FUNDING_LOG, account_rows())
    def no_read(*a):
        pytest.fail("the runner's funding log covers the window")
    g = run(tmp_path, user_funding=no_read, address=None)
    assert g["parts"]["funding_testnet"] == pytest.approx(-0.05 / EQ_T) and g["funding_source"].startswith("testnet/funding.jsonl")


@pytest.mark.parametrize("how", ["no address", "read fails", "other account"])
def test_funding_absent_is_labelled_and_the_split_stays_closed(tmp_path, how):
    world(tmp_path)
    def fails(*a):
        raise requests.ConnectionError("down")
    kw = {"no address": dict(address=None), "read fails": dict(user_funding=fails),
          "other account": dict(user_funding=lambda a, s, e: account_rows(szi_ok=False))}[how]
    g = run(tmp_path, **kw)
    p = g["parts"]
    assert p["funding_testnet"] is None
    assert sum(v for v in p.values() if v is not None) == pytest.approx(g["gap_to_paper"], abs=1e-12)
    assert p["rest"] == pytest.approx(-0.05 / EQ_T, abs=1e-9)                 # the unread funding is what is left
    text = "\n".join(tg.lines(g))
    assert "funding, testnet  unavailable" in text and "could not be read" in text
    assert "funding testnet unavailable" in tg.status_line("stack_max", tmp_path)


def test_recorded_marks_price_the_testnet_legs(tmp_path):
    """A cycle that records the testnet's marks prices the real legs at them, as the account equity does; candles are the fallback."""
    lift = 0.7
    marks = {c: {"t": "2026-11-09T%s:00:40+00:00" % t, "testnet": {"AAA": price(tg.TESTNET, "AAA", pd.Timestamp("2026-11-09 %s:00" % t)) + (lift if c == "c4" else 0.0)},
                 "mainnet": {"AAA": price(tg.MAINNET, "AAA", pd.Timestamp("2026-11-09 %s:00" % t))}}
             for c, t in (("c1", "05:20"), ("c2", "06:20"), ("c3", "07:20"), ("c4", "08:20"))}
    world(tmp_path, marks=marks, equity_dollars=book_dollars() + 1.5 * lift)
    asked = []
    g = run(tmp_path, asked)
    assert g["prices"]["testnet_edges"] == "recorded marks" and g["prices"]["cycles_with_marks"] == 4
    assert tg.TESTNET not in dict(asked)                                      # no testnet candles wanted at the edges
    assert "AAA" not in dict(asked)[tg.MAINNET]                               # the real fill took its cycle's mainnet mark
    assert abs(g["parts"]["rest"]) < 1e-9
    pm = lambda t: price(tg.MAINNET, "AAA", t)
    pt = lambda t: price(tg.TESTNET, "AAA", t)
    at_test = 1.0 * (pt(E) + lift - pt(S)) + 0.5 * (pt(E) + lift - 102.0)
    at_main = 1.0 * (pm(E) - pm(S)) + 0.5 * (pm(E) - pm(pd.Timestamp("2026-11-09 06:20")))
    assert g["parts"]["testnet_prices"] == pytest.approx((at_test - at_main) / EQ_T)


def test_old_saved_report_still_reads(tmp_path):
    p = tmp_path / "stack_max" / "testnet" / tg.OUT
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"runner": "stack_max", "status": "ok", "from": "2026-11-09 05:03", "to": "2026-11-12 05:55", "gap_to_paper_prices": -0.006,
                             "parts": {"testnet_prices": -0.0047, "tracking": -0.0066, "fees": -0.0008, "slippage": -0.0011, "rest": 0.0071}}), encoding="utf-8")
    assert "old format" in tg.status_line("stack_max", tmp_path)
    assert tg.same_span_line(tg.saved("stack_max", tmp_path)) == ""
