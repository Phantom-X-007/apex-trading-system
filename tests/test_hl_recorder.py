"""The tape must be readable after a crash, keep every trade, and never make a thin book look cheap."""
import ast
import gzip
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_recorder as hr

T = int(pd.Timestamp("2026-11-05 10:00:00").timestamp() * 1000)


def rec(tmp_path):
    return hr.Recorder(hr.Tape(tmp_path))


def test_trades_keep_both_wallets_and_are_never_thinned(tmp_path):
    r = rec(tmp_path)
    for k in range(5):
        r.handle({"channel": "trades", "data": [{"time": T + k, "coin": "BTC", "side": "B", "px": "100", "sz": "1", "tid": k, "users": ["0xa", "0xb"]}]})
    r.tape.flush()
    d = hr.read_tape("trades", tmp_path)
    assert len(d) == 5 and d["buyer"].iloc[0] == "0xa" and d["seller"].iloc[0] == "0xb"


def test_trades_replayed_on_reconnect_count_once(tmp_path):
    """3.7 % of the first tape was replays, which would have flattered maker fills and wallet flow."""
    r = rec(tmp_path)
    x = {"time": T, "coin": "BTC", "side": "B", "px": "100", "sz": "1", "tid": 7, "users": ["0xa", "0xb"]}
    r.handle({"channel": "trades", "data": [x]})
    r.tape.flush()
    r.handle({"channel": "trades", "data": [x, {**x, "tid": 8}, {**x, "coin": "ETH"}]})
    r.tape.flush()
    assert len(hr.read_tape("trades", tmp_path)) == 3                  # the same id on another coin is another trade


def test_bbo_and_book_are_thinned_per_coin(tmp_path):
    r = rec(tmp_path)
    lv = {"px": "100", "sz": "1", "n": 1}
    for k in (0, 500, 1000):
        r.handle({"channel": "bbo", "data": {"coin": "BTC", "time": T + k, "bbo": [lv, lv]}})
    r.handle({"channel": "bbo", "data": {"coin": "ETH", "time": T, "bbo": [lv, lv]}})
    for k in (0, 5000, 10000):
        r.handle({"channel": "l2Book", "data": {"coin": "BTC", "time": T + k, "levels": [[lv], [lv]]}})
    r.tape.flush()
    assert len(hr.read_tape("bbo", tmp_path)) == 3
    assert len(hr.read_tape("book", tmp_path)) == 4                    # 2 snapshots, one level a side


def test_empty_side_of_the_book_does_not_crash(tmp_path):
    r = rec(tmp_path)
    r.handle({"channel": "bbo", "data": {"coin": "X", "time": T, "bbo": [None, {"px": "1", "sz": "1", "n": 1}]}})
    r.tape.flush()
    assert len(hr.read_tape("bbo", tmp_path)) == 1


def test_context_is_recorded_once_a_minute(tmp_path):
    r = rec(tmp_path)
    ctx = {"coin": "BTC", "ctx": {"markPx": "100", "oraclePx": "100", "midPx": "100", "funding": "0.0000125", "premium": "0.0001", "openInterest": "5", "dayNtlVlm": "9"}}
    for k in (0, 1000, 60000):
        r.handle({"channel": "activeAssetCtx", "data": ctx}, now_ms=T + k)
    r.tape.flush()
    d = hr.read_tape("ctx", tmp_path)
    assert len(d) == 2 and d["premium"].iloc[0] == 0.0001


def test_each_flush_survives_on_its_own_and_splits_by_hour(tmp_path):
    t = hr.Tape(tmp_path)
    t.add("trades", [T, "BTC", "B", 1, 1, 1, "a", "b"])
    t.flush()
    t.add("trades", [T + 1, "BTC", "B", 1, 1, 2, "a", "b"])
    t.flush()
    t.add("trades", [T + 3_600_000, "BTC", "B", 1, 1, 3, "a", "b"])
    t.flush()
    files = sorted((tmp_path / "trades").glob("*/*.csv.gz"))
    assert len(files) == 2
    with gzip.open(files[0], "rt", encoding="utf-8") as f:
        assert len(f.read().strip().splitlines()) == 3                 # one header, two rows
    assert len(hr.read_tape("trades", tmp_path)) == 3


@pytest.mark.skipif(sys.platform != "win32", reason="Windows attribute")
def test_tape_is_excluded_from_search_indexing_and_new_files_inherit_it(tmp_path):
    NOT_INDEXED = 0x2000
    t = hr.Tape(tmp_path / "tape")
    t.add("trades", [T, "BTC", "B", 1, 1, 1, "a", "b"])
    t.flush()
    f = next((tmp_path / "tape" / "trades").glob("*/*.csv.gz"))
    assert os.stat(tmp_path / "tape").st_file_attributes & NOT_INDEXED
    assert os.stat(f).st_file_attributes & NOT_INDEXED


def test_walk_cost():
    book = [(101.0, 10.0), (102.0, 10.0)]
    assert hr.walk_cost_bp(book, 100.0, 505.0) == pytest.approx(100.0)
    usd = 1010.0 + 510.0
    assert hr.walk_cost_bp(book, 100.0, usd) == pytest.approx((usd / (10 + 5) / 100 - 1) * 1e4)


def test_thin_book_is_unknown_and_never_reads_as_cheap():
    assert np.isnan(hr.walk_cost_bp([(100.01, 0.1)], 100.0, 1_000_000.0))


def test_costs_from_a_tape(tmp_path):
    r = rec(tmp_path)
    r.handle({"channel": "l2Book", "data": {"coin": "BTC", "time": T, "levels": [[{"px": "99.99", "sz": "1000", "n": 1}], [{"px": "100.01", "sz": "1000", "n": 1}]]}})
    r.tape.flush()
    t = hr.costs(tmp_path)
    assert t.loc["BTC", "bp_1k"] == pytest.approx(1.0, abs=0.01)
    assert t.loc["BTC", "too_thin_100k"] == 0.0                        # 1000 x 100.01 is just over $100k


def test_subscriptions_cover_every_kind():
    s = hr.subscriptions(["BTC"])
    assert {x["subscription"]["type"] for x in s} == {"trades", "bbo", "l2Book", "activeAssetCtx"}


def test_recorder_cannot_trade_or_sign():
    src = Path("apex/hl_recorder.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.names[0].name for n in ast.walk(tree) if isinstance(n, ast.Import)} | {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any("ccxt" in x or "eth_account" in x or "execution" in x or "desk" in x for x in names)
    assert "/exchange" not in src and '"type": "order"' not in src


def test_a_closed_day_append_waits_while_the_compactor_holds_the_lock_and_today_never_waits(tmp_path):
    from apex import compact
    t = hr.Tape(tmp_path)
    now = int(time.time() * 1000)
    t.add("trades", [T, "BTC", "B", 1, 1, 1, "a", "b"])                 # a replayed old trade: a closed day
    t.add("trades", [now, "BTC", "B", 1, 1, 2, "a", "b"])
    with compact.writer_lock(tmp_path) as held:
        assert held
        assert t.flush() == 1                                           # today's row is written, the old one kept
        assert len(t.buf) == 1
    assert t.flush() == 1 and not t.buf
    assert sorted(hr.read_tape("trades", tmp_path)["tid"]) == [1, 2]
