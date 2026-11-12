"""The testnet gap split, the execution meter, and openssl found off the path. No network, no real state."""
import gzip
import json

import numpy as np
import pandas as pd
import pytest

from apex import exec_meter as em
from apex.fund import ledger_verify as lv
from apex.live import testnet_gap as tg

T0 = pd.Timestamp("2026-11-09 05:10")


def _jl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _cycle(t, equity, coin="AAA", side=1, qty=1.0, px=100.0):
    return {"ran": t.isoformat(), "equity": equity, "orders": [{"coin": coin, "side": side, "qty": qty, "mid": px}],
            "fills": [{"coin": coin, "ok": True, "filled_qty": qty, "avg_px": px, "error": ""}], "spot_orders": []}


def _world(tmp_path):
    """Paper holds 1 AAA and 1 BBB on $1,000. The testnet copy holds 1 AAA for real and could not send BBB. Mainnet AAA +2 %, testnet AAA +1 %, BBB +3 %."""
    d = tmp_path / "stack_max"
    end = T0 + pd.Timedelta(hours=3)
    paper = _cycle(T0 - pd.Timedelta(minutes=5), 1000.0)
    paper["orders"].append({"coin": "BBB", "side": 1, "qty": 1.0, "mid": 100.0})
    paper["fills"].append({"coin": "BBB", "ok": True, "filled_qty": 1.0, "avg_px": 100.0, "error": ""})
    _jl(d / "journal.jsonl", [paper, {"ran": end.isoformat(), "equity": 1005.0, "orders": [], "fills": []}])
    _jl(d / "testnet" / "journal.jsonl", [_cycle(T0, 1000.0), {"ran": end.isoformat(), "equity": 1000.8, "orders": [], "fills": []}])
    _jl(d / "testnet_fills.jsonl", [{"t": T0.isoformat() + "+00:00", "kind": "perp", "coin": "AAA", "side": 1, "filled": 1.0, "avg_px": 100.1, "slippage_bp": 10.0, "fee": 0.045, "ok": True},
                                    {"t": T0.isoformat() + "+00:00", "kind": "perp", "coin": "BBB", "side": 1, "filled": None, "avg_px": None, "ok": False}])
    hours = pd.date_range(T0.ceil("h"), end.floor("h"), freq="h")
    up = lambda total: pd.Series(np.linspace(100.0, 100.0 * (1 + total), len(hours)), index=hours)

    def closes(coins, start, stop, url=tg.MAINNET, **kw):
        book = {"AAA": up(0.02), "BBB": up(0.03)} if url == tg.MAINNET else {"AAA": up(0.01)}
        return pd.DataFrame({c: book[c] for c in coins if c in book})
    return tmp_path, closes


def test_the_gap_is_split_into_causes_that_add_up(tmp_path):
    root, closes = _world(tmp_path)
    g = tg.gap("stack_max", root, closes, minutes=lambda wants, url: {}, rates=lambda *a: {}, user_funding=None)   # edges from the nearest hour
    p = g["parts"]
    assert g["status"] == "ok" and g["testnet_return"] == pytest.approx(0.0008)
    assert g["paper_price_gain_modelled"] == pytest.approx(0.005)              # 2 + 3 dollars on 1,000
    assert p["testnet_prices"] == pytest.approx(-0.001)                        # 1 AAA earned 1 % there and 2 % on mainnet
    assert p["tracking"] == pytest.approx(-0.003)                              # the BBB it could not hold
    assert p["fees"] == pytest.approx(-0.000045) and p["slippage"] == pytest.approx(-0.0001001)
    assert p["funding_testnet"] is None                                        # no funding source in this world: rest holds it, labelled
    assert sum(v for v in p.values() if v is not None) == pytest.approx(g["gap_to_paper"]) and g["gap_to_paper"] == pytest.approx(0.0008 - 0.005)
    assert g["tracking_worst"]["BBB"] == pytest.approx(-0.003) and g["real_legs"] == 1
    assert "tracking -0.30%" in tg.status_line("stack_max", root) and any("testnet prices" in l for l in tg.lines(g))


def test_no_split_before_there_are_two_cycles_and_no_line_before_a_split(tmp_path):
    assert tg.gap("stack_max", tmp_path, lambda *a, **k: pd.DataFrame())["status"] == "not enough cycles yet"
    assert tg.status_line("stack_max", tmp_path) == ""


def test_a_deposit_is_not_a_return_and_positions_are_what_was_filled_by_each_hour():
    eq = pd.Series({T0: 700.0, T0 + pd.Timedelta(hours=1): 1000.0, T0 + pd.Timedelta(hours=2): 990.0})
    assert tg.journal_return(eq, eq.index[0], eq.index[-1]) == (pytest.approx(-0.01), 1)
    f = pd.DataFrame({"t": [T0, T0 + pd.Timedelta(hours=1, minutes=30)], "coin": ["AAA", "AAA"], "qty": [2.0, -0.5], "kind": ["real", "real"]})
    hours = pd.date_range(T0.floor("h"), periods=4, freq="h")
    assert tg.positions(f, hours)["AAA"].tolist() == [0.0, 2.0, 1.5, 1.5]      # 05:10 counts from 06:00, 06:40 from 07:00


def _bbo(tape, hour, rows):
    p = tape / "bbo" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(gzip.compress(pd.DataFrame(rows, columns=["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]).to_csv(index=False).encode("utf-8")))


def test_markouts_are_signed_by_the_order_and_a_stale_quote_is_no_price(tmp_path):
    h = T0.floor("h")
    ms = lambda t: int(t.timestamp() * 1000)
    _bbo(tmp_path, h, [[ms(T0) - 1000, "AAA", 99.9, 1, 100.1, 1], [ms(T0) + 59_000, "AAA", 100.9, 1, 101.1, 1], [ms(T0) + 299_000, "AAA", 99.4, 1, 99.6, 1]])
    mids = em.Mids(tmp_path)
    assert mids.at("AAA", T0) == pytest.approx(100.0) and np.isnan(mids.at("AAA", T0 + pd.Timedelta(minutes=30))) and np.isnan(mids.at("ZZZ", T0))
    o = pd.DataFrame({"t": [T0, T0], "coin": ["AAA", "ZZZ"], "side": [-1, 1], "usd": [100.0, 50.0], "equity": [1000.0, 1000.0]})
    m = em.markouts(o, mids)
    assert m["on_tape"].tolist() == [True, False]
    assert m.loc[0, "m60"] == pytest.approx(-100.0) and m.loc[0, "m300"] == pytest.approx(50.0)       # a sell: up 1 % is against it, down 0.5 % is for it
    assert np.isnan(m.loc[0, "m900"])
    s = em.summary(m)
    assert s["on_tape_usd_share"] == pytest.approx(100 / 150) and s["markout"]["60"]["bp"] == pytest.approx(-100.0) and s["markout"]["60"]["cycles"] == 1


def test_turnover_leaves_out_the_build_and_the_first_cycle(tmp_path):
    rows = [_cycle(T0, 1000.0, qty=20.0), _cycle(T0 + pd.Timedelta(days=1), 1000.0, qty=1.0), _cycle(T0 + pd.Timedelta(days=2), 1000.0, qty=1.0)]
    _jl(tmp_path / "stack" / "journal.jsonl", rows)
    res = em.run(("stack", "missing"), tmp_path, tmp_path / "tape", state=tmp_path / "out")
    assert set(res) == {"stack"} and res["stack"]["cycles"] == 3 and res["stack"]["builds_left_out"] == 1
    assert res["stack"]["turnover_x_year"] == pytest.approx(0.2 / 2 * 365)
    assert (tmp_path / "out" / "summary.json").exists() and len(em.lines(res)) == 4


def test_openssl_is_found_in_gits_folder_when_it_is_not_on_the_path(monkeypatch, tmp_path):
    exe = tmp_path / "Git" / "mingw64" / "bin" / "openssl.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.setattr(lv.shutil, "which", lambda name: None)
    for k in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(k, raising=False)
    assert lv.openssl_path() is None
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    assert lv.openssl_path() == str(exe)
    monkeypatch.setattr(lv.shutil, "which", lambda name: "/usr/bin/openssl")
    assert lv.openssl_path() == "/usr/bin/openssl"
