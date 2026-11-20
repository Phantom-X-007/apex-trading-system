"""apex/data_contracts.py on synthetic files: holes, disorder, duplicates, clock domains, schema, and a registry that cannot drift from the writers.
No state/ or data/ folders and no network."""
import json
from pathlib import Path

import pandas as pd
import pytest

from apex import data_contracts as dc
from apex import fullrate, hl_recorder as hr, wallet_book

NOW = pd.Timestamp("2026-11-20 12:00")
T0 = int(pd.Timestamp("2026-11-20 08:00").timestamp() * 1000)        # the tape's day files are UTC; these times are naive-UTC milliseconds
MIN = 60_000


def ms(ts) -> int:
    return int(pd.Timestamp(ts).tz_localize("UTC").timestamp() * 1000) if pd.Timestamp(ts).tzinfo is None else int(pd.Timestamp(ts).timestamp() * 1000)


def tape_with(root: Path, trades):
    """trades: (time_ms, coin, tid) -> the recorder's own writer, so the files are exactly what it makes."""
    t = hr.Tape(root / "data/hl/tape")
    for tm, coin, tid in trades:
        t.add("trades", [tm, coin, "B", "1", "1", tid, "0xa", "0xb"])
    t.flush()
    return t


def rep(root, name, **kw):
    return dc.check(dc.BY_NAME[name], root, days=None, now=NOW, **kw)


def test_nothing_on_disk_is_no_data_not_ok(tmp_path):
    reps = dc.run(tmp_path, days=None, now=NOW)
    assert {r.status for r in reps} == {dc.NO_DATA}


def test_a_dead_stretch_in_the_trade_tape_is_a_hole_and_the_missing_hour_is_named(tmp_path):
    base = ms("2026-11-20 08:00")
    rows = [(base + k * 30_000, "BTC", k) for k in range(20)]                                   # 08:00 to 08:10
    rows += [(base + 2 * 3600_000 + k * 30_000, "BTC", 100 + k) for k in range(20)]              # 10:00 to 10:10: the 09:00 file is absent
    tape_with(tmp_path, rows)
    r = rep(tmp_path, "hl_tape_trades")
    assert r.status == dc.FLAG and r.files == 2
    assert len(r.holes) == 1 and 6600 < r.holes[0].seconds < 6800                                # 08:09:30 to 10:00
    assert r.missing_files == ["2026-11-20 09:00:00"]
    assert r.out_of_order == 0 and r.duplicates == 0


def test_a_hole_with_a_recorded_disconnect_is_explained_and_one_without_is_not(tmp_path):
    base = ms("2026-11-20 08:00")
    rows = [(base + k * 10_000, "BTC", k) for k in range(30)]                                     # 5 minutes
    rows += [(base + 20 * MIN + k * 10_000, "BTC", 100 + k) for k in range(30)]                   # 15 minutes of nothing
    rows += [(base + 60 * MIN + k * 10_000, "BTC", 200 + k) for k in range(30)]                   # 35 minutes of nothing
    t = tape_with(tmp_path, rows)
    t.log_conn("disconnect", base + 6 * MIN, "ConnectionError")
    t.log_conn("connect", base + 19 * MIN)
    r = rep(tmp_path, "hl_tape_trades")
    ex = {h.start.minute: h.explained for h in r.holes}
    assert ex == {4: True, 24: False}, ex
    assert "1 with no disconnect recorded" in " ".join(r.flags)


def test_a_replayed_trade_after_a_reconnect_is_disorder_and_a_duplicate(tmp_path):
    base = ms("2026-11-20 08:00")
    tape_with(tmp_path, [(base + 1000, "BTC", 1), (base + 2000, "BTC", 2), (base + 3000, "BTC", 3)])
    tape_with(tmp_path, [(base + 2000, "BTC", 2), (base + 4000, "BTC", 4)])                       # the next connection replays trade 2
    r = rep(tmp_path, "hl_tape_trades")
    assert r.out_of_order == 1 and r.duplicates == 1


def test_the_same_time_and_a_different_coin_is_not_a_duplicate(tmp_path):
    base = ms("2026-11-20 08:00")
    tape_with(tmp_path, [(base, "BTC", 1), (base, "ETH", 1)])
    assert rep(tmp_path, "hl_tape_trades").duplicates == 0


def _micro(root: Path, kind: str, rows: list, hour="20261120_08", sym="btcusdt"):
    d = root / "data/micro" / sym
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(d / f"{kind}_{hour}.parquet", index=False)


def test_a_micro_book_with_exchange_and_receipt_stamps_in_one_column_is_mixed(tmp_path):
    b = ms("2026-11-20 08:00")
    base = {"bid_px_0": 1.0, "ask_px_0": 1.1}
    _micro(tmp_path, "book", [{"ts": b, "recv": b + 40, "ts_clock": "exch", **base}, {"ts": b + 100, "recv": b + 100, "ts_clock": "recv", **base}])
    r = rep(tmp_path, "micro_book")
    assert any("MIXED clock domains" in f for f in r.flags) and r.clock_values == ["exch", "recv"]


def test_a_pc_clock_ahead_of_the_exchange_shows_as_skew(tmp_path):
    b = ms("2026-11-20 08:00")
    _micro(tmp_path, "book", [{"ts": b + 100 * k, "recv": b + 100 * k + 4000, "ts_clock": "exch", "bid_px_0": 1.0, "ask_px_0": 1.1} for k in range(5)])
    r = rep(tmp_path, "micro_book")
    assert r.skew_ms == 4000.0 and any("clock skew" in f for f in r.flags)


def test_missing_aggregate_trade_ids_are_counted(tmp_path):
    b = ms("2026-11-20 08:00")
    _micro(tmp_path, "trades", [{"ts": b + k, "recv": b + k, "ts_clock": "exch", "agg_id": a, "price": 1.0, "qty": 1.0, "buyer_maker": True} for k, a in enumerate([10, 11, 12, 15, 16])])
    r = rep(tmp_path, "micro_trades")
    assert any("2 aggregate trade ids missing" in f for f in r.flags)


def test_seconds_read_as_milliseconds_are_implausible(tmp_path):
    t = hr.Tape(tmp_path / "data/hl/tape")
    t.add("trades", [int(pd.Timestamp("2026-11-20 08:00").timestamp()), "BTC", "B", "1", "1", 1, "a", "b"])        # seconds, in a milliseconds column
    t.flush()
    r = rep(tmp_path, "hl_tape_trades")
    assert r.rows == 0 and r.implausible == 1 and any("unit" in f for f in r.flags)


def _snap(root: Path, hour: str, started: str, book="wallet_book"):
    d = root / f"state/{book}/snaps/{hour[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"wallet": ["0xa"], "cohort": ["ranked"], "av": [1.0], "coin": ["BTC"], "szi": [1.0], "value": [1.0], "entry": [1.0], "liq": [1.0],
                  "started": [pd.Timestamp(started)]}).to_parquet(d / f"{hour[11:13]}.parquet", index=False)


def test_a_wallet_book_hour_that_was_never_taken_is_a_hole_and_a_missing_file(tmp_path):
    for h in ("08", "09", "11", "12"):
        _snap(tmp_path, f"2026-11-20 {h}", f"2026-11-20 {h}:02")
    r = rep(tmp_path, "wallet_book")
    assert r.missing_files == ["2026-11-20 10:00:00"] and len(r.holes) == 1 and r.holes[0].seconds == 2 * 3600
    ok = tmp_path / "ok"
    for h in ("08", "09", "10"):
        _snap(ok, f"2026-11-20 {h}", f"2026-11-20 {h}:02")
    assert rep(ok, "wallet_book").status == dc.OK


def test_a_missing_column_is_a_schema_flag(tmp_path):
    d = tmp_path / "state/gates/upbit_flags/2026-11-20"
    d.mkdir(parents=True)
    pd.DataFrame({"market": ["KRW-BTC"]}).to_parquet(d / "08.parquet")
    r = rep(tmp_path, "gate_recorder")
    assert r.missing_columns == ["at"] and r.status == dc.FLAG


def test_a_truncated_file_is_listed_unreadable_and_does_not_stop_the_rest(tmp_path):
    _snap(tmp_path, "2026-11-20 08", "2026-11-20 08:02")
    _snap(tmp_path, "2026-11-20 10", "2026-11-20 10:02")
    bad = tmp_path / "state/wallet_book/snaps/2026-11-20/09.parquet"
    bad.write_bytes(b"PAR1 half a file")
    r = rep(tmp_path, "wallet_book")
    assert r.unreadable == ["09.parquet: ArrowInvalid"] or r.unreadable[0].startswith("09.parquet")
    assert r.files == 3 and r.rows == 2


def test_a_missing_day_in_daily_bars_is_a_hole_and_open_labelled_bars_pass(tmp_path):
    d = tmp_path / "data/universe"
    d.mkdir(parents=True)
    pd.DataFrame({"close": 1.0}, index=pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"])).to_parquet(d / "AAAUSDT.parquet")
    pd.DataFrame({"close": 1.0}, index=pd.to_datetime(["2026-11-01", "2026-11-02", "2026-11-05", "2026-11-06"])).to_parquet(d / "BBBUSDT.parquet")
    r = rep(tmp_path, "bars_universe")
    assert [(h.series, h.seconds) for h in r.holes] == [("BBBUSDT", 3 * 86400.0)]
    assert r.out_of_order == 0


def test_venue_funding_reads_an_iso_pc_clock_and_ignores_the_run_log(tmp_path):
    import gzip
    d = tmp_path / "data/venues/funding/binance"
    d.mkdir(parents=True)
    lines = [{"read_at": f"2026-11-20T{h:02d}:05:00Z", "venue_ts": ms(f"2026-11-20 {h:02d}:05") - 100, "venue": "binance", "symbol": "BTCUSDT", "rate": 1e-4, "next_settle_ms": 0} for h in (8, 9, 12)]
    with gzip.open(d / "2026-11-20.jsonl.gz", "wt") as f:
        f.write("".join(json.dumps(x) + "\n" for x in lines))
    runs = tmp_path / "data/venues/funding/_runs"
    runs.mkdir(parents=True)
    (runs / "2026-11-20.jsonl.gz").write_bytes(b"not read")
    r = rep(tmp_path, "venue_funding")
    assert r.files == 1 and r.rows == 3 and len(r.holes) == 1 and r.holes[0].seconds == 3 * 3600 and r.clock == "pc"
    assert r.skew_ms == 100.0 and not r.unreadable


def test_the_report_is_the_same_twice_and_lists_what_it_found(tmp_path):
    _snap(tmp_path, "2026-11-20 08", "2026-11-20 08:02")
    _snap(tmp_path, "2026-11-20 11", "2026-11-20 11:02")
    a = dc.render(dc.run(tmp_path, days=None, now=NOW), "2026-11-20")
    b = dc.render(dc.run(tmp_path, days=None, now=NOW), "2026-11-20")
    assert a == b and "## wallet_book" in a and "hole(s)" in a and "| wallet_book | FLAG |" in a


def test_main_writes_the_dated_report(tmp_path, capsys):
    _snap(tmp_path, "2026-11-20 08", "2026-11-20 08:02")
    assert dc.main(["--root", str(tmp_path), "--out", str(tmp_path / "reports"), "--days", "0", "--only", "wallet_book"]) == 0
    files = list((tmp_path / "reports").glob("data_contracts_*.md"))
    assert len(files) == 1 and "wallet_book" in files[0].read_text()


def test_find_holes_ignores_the_order_the_times_come_in():
    t = pd.Series(pd.to_datetime(["2026-11-20 10:00:00", "2026-11-20 08:00:00", "2026-11-20 08:00:30"]))
    h = dc.find_holes(t, 60)
    assert len(h) == 1 and h[0].seconds == 2 * 3600 - 30 and h[0].start == pd.Timestamp("2026-11-20 08:00:30")


# ------------------------------------------------------------------------------------------------ the registry cannot drift from the writers
def test_every_contract_names_a_real_writer_and_unique_names():
    root = Path(__file__).resolve().parents[1]
    assert len({c.name for c in dc.CONTRACTS}) == len(dc.CONTRACTS)
    for c in dc.CONTRACTS:
        assert (root / c.writer).exists(), c.writer
        assert c.clock in ("exchange", "receipt", "pc", "mixed")


def test_registered_columns_are_the_writers_own_columns():
    for kind in ("trades", "bbo", "book", "ctx"):
        c = dc.BY_NAME[f"hl_tape_{kind}"]
        assert set(c.columns) <= set(hr.FIELDS[kind]) and c.time_col == hr.FIELDS[kind][0]
    assert set(dc.BY_NAME["wallet_book"].columns) == set(wallet_book.SNAP_COLS) | {"started"}
    for kind, name in (("bbo", "fullrate_bbo"), ("trades", "fullrate_trades")):
        assert set(dc.BY_NAME[name].columns) <= set(fullrate.FIELDS[kind])


def test_the_hl_tape_clock_domains_are_the_ones_the_recorder_writes():
    """ctx is stamped with the PC's clock in hl_recorder.Recorder.handle (time.time()); the other three with the feed's own time."""
    assert [dc.BY_NAME[f"hl_tape_{k}"].clock for k in ("trades", "bbo", "book", "ctx")] == ["exchange", "exchange", "exchange", "receipt"]


def test_what_the_micro_recorder_writes_reads_back_clean(tmp_path):
    from apex.micro.recorder import Recorder
    r = Recorder(["BTCUSDT"], str(tmp_path / "data/micro"))
    b = ms("2026-11-20 08:00")
    for k in range(5):
        r.on_message(json.dumps({"stream": "btcusdt@depth20@100ms", "data": {"E": b + 100 * k, "u": 10 + k, "pu": 9 + k, "b": [["100", "1"]], "a": [["101", "2"]]}}), (b + 100 * k + 30) / 1000)
        r.on_message(json.dumps({"stream": "btcusdt@aggTrade", "data": {"a": 500 + k, "T": b + 100 * k, "p": "100", "q": "1", "m": False}}), (b + 100 * k + 30) / 1000)
    r.flush()
    r.log_conn("connect", b)
    for name in ("micro_book", "micro_trades"):
        x = rep(tmp_path, name)
        assert x.rows == 5 and x.status == dc.OK and x.clock_values == ["exch"], (name, x.flags)


def test_a_recorder_that_stopped_hours_ago_is_stale_but_a_download_is_not_judged_by_its_age(tmp_path):
    _snap(tmp_path, "2026-11-20 03", "2026-11-20 03:02")
    assert any("STALE" in f for f in rep(tmp_path, "wallet_book").flags)                    # 9 hours before NOW
    d = tmp_path / "data/universe"
    d.mkdir(parents=True)
    pd.DataFrame({"close": 1.0}, index=pd.to_datetime(["2026-09-29", "2026-09-30"])).to_parquet(d / "AAAUSDT.parquet")
    assert rep(tmp_path, "bars_universe").status == dc.OK


def test_the_checker_is_not_counted_as_a_reader_or_a_recorder_by_the_retirement_list():
    """data_contracts opens every recorder's files to check them. Counted as a reader it would hide the recorders nothing else reads."""
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("recorder_usage", root / "scripts" / "recorder_usage.py")
    ru = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ru)
    rows = ru.usage(root)
    assert "apex/data_contracts.py" not in {r["recorder"] for r in rows}
    assert all("apex/data_contracts.py" not in r["readers"] and "apex/data_contracts.py" not in r["via_import"] for r in rows)
