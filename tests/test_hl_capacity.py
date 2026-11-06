"""Capacity: a size the tape cannot fill or has not seen must never read as cheap or as passed."""
import gzip
import json

import numpy as np
import pytest

from apex import hl_capacity as hc
from apex.hl_recorder import HYPE_SPOT

TARGETS = {"as_of": "2026-11-05", "binance_sleeve_perps": {"BTC": 0.2, "HYPE": -0.05}, "hype_sleeve": {"spot_HYPE": 1 / 3, "perp_HYPE": -1 / 3}}
VOL = {"BTC": 1e9, "HYPE": 1e8, HYPE_SPOT: 1e8}


def snap(mid=100.0, size=1e6, tick=0.01):
    """size: dollars at each of 20 levels on both sides."""
    bids = [(mid - tick * (i + 1), size / (mid - tick * (i + 1))) for i in range(20)]
    asks = [(mid + tick * (i + 1), size / (mid + tick * (i + 1))) for i in range(20)]
    return hc.Snapshot(mid, bids, asks)


DEEP = {c: [snap()] * 3 for c in ("BTC", "HYPE", HYPE_SPOT)}


def test_positions_add_the_hedge_to_the_sleeve_and_keep_spot_apart():
    p = hc.positions(TARGETS, 1000.0)
    assert p["BTC"] == pytest.approx(200) and p["HYPE"] == pytest.approx(-50 - 1000 / 3) and p[HYPE_SPOT] == pytest.approx(1000 / 3)


def test_a_position_costs_the_side_it_trades_into():
    lopsided = hc.Snapshot(100.0, [(99.0, 1e6)], [(100.1, 1e6)])
    assert hc.cost_at([lopsided], 1000.0)[0] == pytest.approx(10.0)      # a buy lifts the ask
    assert hc.cost_at([lopsided], -1000.0)[0] == pytest.approx(100.0)    # a short hits the bid


def test_too_thin_is_counted_never_priced_as_cheap():
    bp, _, thin = hc.cost_at([snap(size=10.0)], 1e6)
    assert np.isnan(bp) and thin == 1.0


def test_only_the_snapshots_that_fill_are_priced_and_the_rest_are_reported():
    bp, _, thin = hc.cost_at([snap(), snap(size=10.0)], 1000.0)
    assert np.isfinite(bp) and thin == 0.5


def test_deep_cheap_book_passes():
    r = hc.at_equity(TARGETS, DEEP, VOL, 10_000)
    assert r["ok"] and r["measured"] == pytest.approx(1.0) and r["cost_bp"] < r["assumed_bp"]


def test_a_market_with_no_tape_fails_the_size():
    r = hc.at_equity(TARGETS, {k: v for k, v in DEEP.items() if k != "BTC"}, VOL, 10_000)
    assert not r["ok"] and r["no_tape"] == ["BTC"]


def test_a_thin_market_fails_rather_than_dropping_out_of_the_average():
    r = hc.at_equity(TARGETS, {**DEEP, "BTC": [snap(size=1.0)]}, VOL, 10_000)
    assert not r["ok"] and r["thin"] == ["BTC"] and r["measured"] < 1


def test_a_position_large_against_its_volume_fails_even_with_a_deep_book():
    r = hc.at_equity(TARGETS, DEEP, {**VOL, "BTC": 100_000.0}, 10_000)
    assert not r["ok"] and r["too_big"] == ["BTC"]


def test_a_coin_with_no_volume_figure_fails():
    r = hc.at_equity(TARGETS, DEEP, {k: v for k, v in VOL.items() if k != "BTC"}, 10_000)
    assert not r["ok"] and "BTC" in r["too_big"]


def test_cost_over_the_assumption_fails():
    wide = hc.Snapshot(100.0, [(90.0, 1e6)], [(110.0, 1e6)])
    r = hc.at_equity(TARGETS, {c: [wide] for c in DEEP}, VOL, 10_000)
    assert not r["ok"] and not r["no_tape"] and not r["thin"] and not r["too_big"]


def test_capacity_stops_at_the_first_failure():
    rows = [{"equity": 10, "ok": True}, {"equity": 100, "ok": False}, {"equity": 1000, "ok": True}]
    assert hc.capacity(rows) == 10
    assert hc.capacity([{"equity": 10, "ok": False}]) == 0


def test_large_coins_get_the_tight_assumption_and_the_rest_the_wide_one():
    vols = {f"C{i}": 1e9 - i for i in range(12)}
    assert hc.assumed_bp("C0", vols) == hc.ASSUMED_LARGE_BP and hc.assumed_bp("C11", vols) == hc.ASSUMED_SMALL_BP
    assert hc.assumed_bp(HYPE_SPOT, vols) == hc.ASSUMED_SPOT_BP and hc.assumed_bp("NEW", vols) == hc.ASSUMED_SMALL_BP


def _write(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(header + "\n" + "\n".join(rows) + "\n")


def test_reads_the_tape_samples_it_and_skips_a_damaged_file(tmp_path):
    h = "time,coin,side,level,px,sz,n"
    rows = []
    for t in (0, 10_000, 60_000):
        rows += [f"{t},BTC,B,0,99,10,1", f"{t},BTC,A,0,101,10,1", f"{t},OTHER,B,0,1,1,1"]
    _write(tmp_path / "book/2026-11-06/00.csv.gz", h, rows)
    (tmp_path / "book/2026-11-06/01.csv.gz").write_bytes(b"not gzip")
    snaps, skipped = hc.load_snapshots(tmp_path, ["BTC"], sample_s=60)
    assert skipped == 1 and set(snaps) == {"BTC"} and len(snaps["BTC"]) == 2
    assert snaps["BTC"][0].mid == 100 and snaps["BTC"][0].asks == [(101, 10)]


def test_a_book_with_one_side_missing_is_not_a_snapshot(tmp_path):
    _write(tmp_path / "book/2026-11-06/00.csv.gz", "time,coin,side,level,px,sz,n", ["0,BTC,B,0,99,10,1"])
    assert hc.load_snapshots(tmp_path, ["BTC"])[0] == {}


def test_report_end_to_end(tmp_path, capsys):
    t = tmp_path / "targets.json"
    t.write_text(json.dumps(TARGETS), encoding="utf-8")
    book = []
    for c in ("BTC", "HYPE", HYPE_SPOT):
        book += [f"0,{c},B,0,99.99,1000000,1", f"0,{c},A,0,100.01,1000000,1"]
    _write(tmp_path / "book/2026-11-06/00.csv.gz", "time,coin,side,level,px,sz,n", book)
    _write(tmp_path / "ctx/2026-11-06/00.csv.gz", "time,coin,mark,oracle,mid,funding,premium,oi,day_ntl", [f"0,{c},,,,,,,{v}" for c, v in VOL.items()])
    r = hc.report(tmp_path, t, equities=(10_000, 100_000_000))
    assert r["capacity"] == 10_000 and "capacity on this tape: 10,000" in capsys.readouterr().out
