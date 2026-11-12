"""The wallet book's derived-signal copy and its kept-alive reads: the signals must be the same, copy or no copy."""
import os
import shutil

import numpy as np
import pandas as pd
import pytest

from apex import wallet_book as wb

H0 = pd.Timestamp("2026-11-01 00:00")
COINS = ["BTC", "ETH", "SOL", "DOGE", "HYPE", "XRP"]


def _write(state, hour, rows):
    d = pd.DataFrame(rows, columns=wb.SNAP_COLS)
    d["started"] = hour + pd.Timedelta(minutes=7)
    p = wb.snap_path(state, hour)
    p.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(p, index=False)


def _book(state, hours=40, seed=3):
    g = np.random.default_rng(seed)
    for i in range(hours):
        rows = []
        for w in range(24):
            group = "ranked" if w < 12 else "big"
            av = float(g.choice([500.0, 2e5, 1e6]))
            rows.append({"wallet": f"0x{w:02d}", "cohort": group, "av": av, "coin": "", "szi": 0.0, "value": 0.0, "entry": np.nan, "liq": np.nan})
            for c in COINS:
                if g.random() < 0.6 and not (i == 5 and group == "big") and not (i == 9 and group == "ranked"):
                    v = float(g.normal(0, av))
                    rows.append({"wallet": f"0x{w:02d}", "cohort": group, "av": av, "coin": c, "szi": np.sign(v) or 1.0, "value": v, "entry": 1.0, "liq": np.nan})
        if i == 13:
            rows = [r for r in rows if r["coin"] == ""]                 # everyone flat: an empty hour
        _write(state, H0 + pd.Timedelta(hours=i), rows)


def _same(a, b):
    assert a.keys() == b.keys()
    for k in a:
        pd.testing.assert_frame_equal(a[k], b[k], check_exact=True)


def test_cached_signals_equal_the_uncached_cold_warm_and_rebuilt(tmp_path):
    state = tmp_path / "wb"
    _book(state)
    index = pd.date_range(H0 - pd.Timedelta(hours=3), H0 + pd.Timedelta(hours=45), freq="h")
    ref = wb.signals(index, state, cache=False)
    assert len(ref["ranked_chg"].columns) > 0                            # the 24-hour change is covered too
    wb._SEEN.clear()
    _same(wb.signals(index, state), ref)                                 # builds state/derived
    cached = sorted((state / "derived").rglob("*.parquet"))
    assert len(cached) == 39                                             # the empty hour is not kept
    wb._SEEN.clear()
    _same(wb.signals(index, state), ref)                                 # read from the copies
    _same(wb.signals(index, state), ref)                                 # from memory
    shutil.rmtree(state / "derived")
    wb._SEEN.clear()
    _same(wb.signals(index, state), ref)                                 # a deleted copy rebuilds the same
    assert wb.snap_hours(state) == [H0 + pd.Timedelta(hours=i) for i in range(40)]      # the copies are not snapshots


def test_a_snapshot_newer_than_its_copy_is_read_again(tmp_path):
    state = tmp_path / "wb"
    _book(state, hours=3)
    index = pd.date_range(H0, H0 + pd.Timedelta(hours=2), freq="h")
    wb._SEEN.clear()
    wb.signals(index, state)
    _book(state, hours=3, seed=11)                                       # rewritten after its copy was made
    src = wb.snap_path(state, H0)
    later = wb.derived_path(state / "derived", H0).stat().st_mtime_ns + 10_000_000
    os.utime(src, ns=(later, later))
    wb._SEEN.clear()
    _same(wb.signals(index, state), wb.signals(index, state, cache=False))


def test_a_copy_folder_can_be_elsewhere_and_the_book_is_left_alone(tmp_path):
    state, cache = tmp_path / "wb", tmp_path / "elsewhere"
    _book(state, hours=4)
    index = pd.date_range(H0, H0 + pd.Timedelta(hours=3), freq="h")
    wb._SEEN.clear()
    _same(wb.signals(index, state, cache=cache), wb.signals(index, state, cache=False))
    assert not (state / "derived").exists() and len(list(cache.rglob("*.parquet"))) == 4


def test_snapshot_reads_go_over_the_kept_alive_connection_with_the_same_backoff(monkeypatch):
    sent, slept = [], []

    class R:
        def __init__(self, code):
            self.status_code, self.ok = code, code < 400

        def json(self):
            return {"marginSummary": {"accountValue": "1"}}

    answers = iter([R(429), R(502), R(200)])
    monkeypatch.setattr(wb.keepalive, "post", lambda url, **k: sent.append((url, k)) or next(answers))
    monkeypatch.setattr(wb.time, "sleep", slept.append)
    assert wb._state("0xabc") == {"marginSummary": {"accountValue": "1"}}
    assert sent[0] == (wb.INFO, {"json": {"type": "clearinghouseState", "user": "0xabc"}, "timeout": 30}) and len(sent) == 3
    assert slept == [wb.PAUSE_S, 15, wb.PAUSE_S, 30, wb.PAUSE_S]

    def down(url, **k):
        raise wb.requests.ConnectionError("reset")

    monkeypatch.setattr(wb.keepalive, "post", down)
    slept.clear()
    assert wb._state("0xabc") is None and slept == [wb.PAUSE_S] * 4
    monkeypatch.setattr(wb.keepalive, "post", lambda url, **k: R(404))
    assert wb._state("0xabc") is None
