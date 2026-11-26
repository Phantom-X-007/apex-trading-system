"""Offline tests for the production tape collector's parsers, site guard and sequence tracker.

No network: every frame comes from tests/fixtures/venue_tape (see its README for provenance).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from apex.strategies.production_rescore import venue_tape as vt

FIX = Path(__file__).resolve().parent / "fixtures" / "venue_tape"
REPO = Path(__file__).resolve().parents[1]


def frames(name: str) -> list[str]:
    return [ln for ln in (FIX / f"{name}.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]


def parse_all(venue: str, name: str | None = None) -> list[dict]:
    out = []
    for f in frames(name or venue):
        out.extend(vt.parse(venue, f))
    return out


def test_hyperliquid_frames_keep_block_time_and_string_prices():
    recs = parse_all("hyperliquid")
    assert [r["ch"] for r in recs] == ["book", "bbo", "trade"]
    book, bbo, trade = recs
    assert book["ex_ms"] == 1795654993276 and book["b"][0] == ["60744.0", "9.76324"]
    assert bbo["ex_ms"] == 1795654993621 and bbo["a"] == [["60748.0", "1.83486"]]
    assert trade["t"][0] == ["60748.0", "0.00441", "sell", 1795654987395, "32642801729625"]
    assert trade["t"][1][2] == "buy"
    for r in recs:  # venue precision preserved: never floats
        for lv in (r["b"] or []) + (r["a"] or []):
            assert all(isinstance(x, str) for x in lv)


def test_binance_spot_bookticker_has_no_event_time():
    bbo, depth, agg = parse_all("binance_spot")
    assert bbo["ch"] == "bbo" and bbo["ex_ms"] is None and bbo["seq"] == 103735990966
    assert depth["ch"] == "book" and depth["kind"] == "delta" and depth["ex_ms"] == 1795654993700
    assert depth["a"][1] == ["60750.00000000", "0.00000000"]
    assert agg["ch"] == "trade" and agg["ex2_ms"] == 1795654993704
    assert agg["t"][0][2] == "buy"  # m == false: buyer was the taker


def test_binance_usdm_carries_event_and_transaction_time():
    bbo, depth, agg = parse_all("binance_usdm")
    assert (bbo["ex_ms"], bbo["ex2_ms"]) == (1795654993692, 1795654993690)
    assert depth["seq"] == 400900230 and depth["ex2_ms"] == 1795654993788
    assert agg["t"][0][2] == "sell"  # m == true: buyer was the maker, the aggressor sold


def test_bybit_orderbook_and_trades():
    recs = parse_all("bybit_linear")
    chans = [(r["ch"], r["kind"]) for r in recs]
    assert chans == [("book", "snapshot"), ("book", "delta"), ("book", "delta"), ("bbo", "snapshot"), ("trade", None)]
    assert recs[0]["ex_ms"] == 1795654993500 and recs[0]["ex2_ms"] == 1795654993498
    assert recs[-1]["t"][0] == ["60720.00", "0.010", "buy", 1795654993598, "20f43950-d8dd-5b31-9112-a178eb6023af"]


def test_okx_channels_and_pong():
    recs = parse_all("okx")
    assert [r["ch"] for r in recs] == ["bbo", "book", "trade"]
    assert recs[0]["ex_ms"] == 1795654993610 and recs[0]["seq"] == 3418913620
    assert recs[0]["b"] == [["60720", "256"]]
    assert vt.parse("okx", "pong") == []


def test_seq_tracker_flags_bybit_gap_and_hl_time_going_back():
    st = vt.SeqTracker()
    states = [st.update(r) for r in parse_all("bybit_linear")]
    # snapshot u=..288 starts, delta ..289 ok, delta ..291 skips ..290 -> gap
    assert states[:3] == ["start", "ok", "gap"] and st.gaps == 1
    st2 = vt.SeqTracker()
    a = {"v": "hyperliquid", "ch": "bbo", "sym": "BTC", "seq": None, "ex_ms": 10, "kind": None}
    b = dict(a, ex_ms=9)
    assert st2.update(a) == "start" and st2.update(b) == "backwards" and st2.backwards == 1


def test_site_guard_blocks_pc_and_any_proxy():
    vt.check_site(["hyperliquid"], env={})  # allowed on the PC
    for key in ("binance_usdm", "bybit_linear", "okx", "binance_spot"):
        with pytest.raises(vt.SiteGuardError):
            vt.check_site([key], env={})
        vt.check_site([key], env={vt.SITE_ENV: vt.SERVER_SITE})
    with pytest.raises(vt.SiteGuardError):
        vt.check_site(["hyperliquid"], env={vt.SITE_ENV: vt.SERVER_SITE, "HTTPS_PROXY": "http://x"})
    with pytest.raises(vt.SiteGuardError):
        vt.check_site(["nope"], env={})


def test_collector_cli_refuses_blocked_venue_on_pc(monkeypatch):
    import importlib.util

    for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy", vt.SITE_ENV):
        monkeypatch.delenv(k, raising=False)
    spec = importlib.util.spec_from_file_location("collect_venue_tape", REPO / "scripts" / "collect_venue_tape.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["--venue", "okx", "--symbols", "BTC-USDT-SWAP"]) == 2  # refused before any socket


def test_subscriptions_and_urls():
    hl = vt.subscriptions("hyperliquid", ["BTC"])
    assert {m["subscription"]["type"] for m in hl} == {"l2Book", "bbo", "trades"}
    assert vt.ws_url("binance_usdm", ["BTCUSDT"]).endswith("btcusdt@bookTicker/btcusdt@depth5@100ms/btcusdt@aggTrade")
    by = vt.subscriptions("bybit_linear", ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"])
    assert all(len(m["args"]) <= 10 for m in by) and sum(len(m["args"]) for m in by) == 12
    ok = vt.subscriptions("okx", ["BTC-USDT-SWAP"])[0]
    assert {a["channel"] for a in ok["args"]} == {"bbo-tbt", "books5", "trades"}
    assert vt.ping_message("okx") == "ping" and vt.ping_message("binance_spot") is None


def test_clock_probe_and_tape_path():
    r = vt.clock_probe_record("binance_usdm", 1, 2, {"serverTime": 1795654993657})
    assert r == {"v": "binance_usdm", "ch": "clock", "ex_ms": 1795654993657, "send_ns": 1, "rx_ns": 2}
    assert vt.clock_probe_record("okx", 1, 2, {"code": "0", "data": [{"ts": "1795654993657"}]})["ex_ms"] == 1795654993657
    assert vt.clock_probe_record("bybit_linear", 1, 2, {"time": 1795654993657})["ex_ms"] == 1795654993657
    p = vt.tape_path("root", "okx", 1795654993657)
    assert Path(p).parts[-3:] == ("okx", "20261126", "01.jsonl")


def test_venue_tape_module_is_offline_and_keyless():
    src = (REPO / "apex" / "strategies" / "production_rescore" / "venue_tape.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {"socket", "urllib", "requests", "websockets", "aiohttp", "eth_account", "hyperliquid"}
    assert "private_key" not in src.lower() and "secret" not in src.lower()
