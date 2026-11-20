"""apex/shocks: each detector on synthetic records, the link map, idempotence, cooldown, isolation, recent()."""
import gzip
import json

import numpy as np
import pandas as pd
import pytest

from apex import shocks as sh

NOW = pd.Timestamp("2026-11-20 10:20")


def P(tmp):
    return {"wallet": tmp / "wallet", "vault": tmp / "vault", "gates": tmp / "gates", "notices": tmp / "notices.parquet", "tape": tmp / "tape",
            "liquidated": tmp / "liq.parquet", "outcomes": tmp / "outcomes", "sectors": tmp / "sectors.json"}


def snap(root, hour, rows, cols):
    p = root / "snaps" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows, columns=cols).to_parquet(p, index=False)


WC = ["wallet", "cohort", "av", "coin", "szi", "value", "entry", "liq"]


def wrow(w, coin, value, cohort="ranked", liq=np.nan):
    return [w, cohort, 5e6, coin, 1.0 if value > 0 else -1.0, value, 100.0, liq]


def flat(w, cohort="ranked"):
    return [w, cohort, 5e6, "", 0.0, 0.0, np.nan, np.nan]


def ctx(tape, hour, rows):
    p = tape / "ctx" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.csv.gz"
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = ["time,coin,mark,oracle,mid,funding,premium,oi,day_ntl"]
    for t, coin, mark, oracle, fund in rows:
        lines.append(f"{int(t.timestamp() * 1000)},{coin},{mark},{oracle},{mark},{fund},0,1,1")
    p.write_bytes(gzip.compress("\n".join(lines).encode()))


def events(out):
    return [json.loads(x) for f in sorted(out.glob("*.jsonl")) for x in f.read_text().splitlines()]


def test_wallet_exit_and_links(tmp_path):
    p = P(tmp_path)
    prev = [wrow(f"w{i}", "SOL", 400_000) for i in range(4)] + [wrow(f"w{i}", "AVAX", 100_000) for i in range(4)] + [wrow("w0", "DOGE", 50_000, "big")]
    now_rows = [wrow("w0", "SOL", 100_000), wrow("w1", "SOL", 400_000), wrow("w2", "SOL", 150_000), wrow("w3", "SOL", 400_000)] + [wrow(f"w{i}", "AVAX", 100_000) for i in range(4)] + [flat("w4")]
    snap(p["wallet"], pd.Timestamp("2026-11-20 08:00"), prev, WC)
    snap(p["wallet"], pd.Timestamp("2026-11-20 09:00"), now_rows, WC)
    p["sectors"].write_text(json.dumps({"layer-1": ["SOL", "AVAX", "NEAR"], "memes": ["DOGE"]}))
    ctx(p["tape"], pd.Timestamp("2026-11-20 09:00"), [(pd.Timestamp("2026-11-20 09:30"), c, 10, 10, 0.00001) for c in ("SOL", "AVAX", "NEAR", "DOGE")])
    out = tmp_path / "out"
    r = sh.scan(NOW, out, p)
    ev = [e for e in events(out) if e["type"] == "skilled_wallet_exit"]
    assert len(ev) == 1 and r["sources"]["wallet_book"] == 1
    e = ev[0]
    assert e["coin"] == "SOL" and e["size"] == 300_000 + 250_000 and e["size_unit"] == "usd" and e["detail"]["holders_exiting"] == 2 and e["detail"]["side"] == "long"
    assert e["detected_at"] == "2026-11-20T10:20:00Z" and e["event_time"] == "2026-11-20T10:00:00Z" and e["source"].endswith("09.parquet")
    assert e["links"]["sector"] == ["AVAX", "NEAR"]    # DOGE is another sector, so it is not linked even though the big cohort holds it
    assert "AVAX" in e["links"]["books"] and set(e["linked"]) >= {"AVAX"}
    assert "DOGE" not in e["linked"]


def test_exit_below_thresholds_and_big_cohort_ignored(tmp_path):
    p = P(tmp_path)
    snap(p["wallet"], pd.Timestamp("2026-11-20 08:00"), [wrow("a", "SOL", 400_000), wrow("b", "SOL", 90_000), wrow("c", "ETH", 3_000_000, "big")], WC)
    snap(p["wallet"], pd.Timestamp("2026-11-20 09:00"), [wrow("a", "SOL", 300_000), flat("b"), flat("c", "big")], WC)     # a cut by a quarter; b is too small; c is not ranked
    assert sh.scan(NOW, tmp_path / "out", p)["new"] == 0


def test_vault_exit_user_only(tmp_path):
    p = P(tmp_path)
    cols = ["vault", "group", "av", "coin", "szi", "value", "entry", "lev", "upnl"]
    snap(p["vault"], pd.Timestamp("2026-11-20 08:00"), [["v1", "user", 1e7, "ETH", 1, 1_500_000, 1, 3, 0], ["h", "hlp", 1e8, "ETH", 1, 9e7, 1, 3, 0]], cols)
    snap(p["vault"], pd.Timestamp("2026-11-20 09:00"), [["v1", "user", 1e7, "", 0, 0, np.nan, np.nan, 0], ["h", "hlp", 1e8, "", 0, 0, np.nan, np.nan, 0]], cols)
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    ev = events(out)
    assert [(e["type"], e["coin"], e["size"]) for e in ev] == [("vault_exit", "ETH", 1_500_000)]


def test_old_snapshot_pair_is_left_to_an_earlier_scan(tmp_path):
    p = P(tmp_path)
    snap(p["wallet"], pd.Timestamp("2026-11-20 03:00"), [wrow("a", "SOL", 900_000)], WC)
    snap(p["wallet"], pd.Timestamp("2026-11-20 04:00"), [flat("a")], WC)
    assert sh.scan(NOW, tmp_path / "out", p)["new"] == 0


def test_funding_spike_and_oracle_gap(tmp_path):
    p = P(tmp_path)
    ctx(p["tape"], pd.Timestamp("2026-11-19 14:00"), [(pd.Timestamp("2026-11-19 14:10"), c, 100, 100, 0.0000125) for c in ("AAA", "BBB", "CCC")])
    ctx(p["tape"], pd.Timestamp("2026-11-20 05:00"), [(pd.Timestamp("2026-11-20 05:10"), c, 100, 100, 0.00001) for c in ("AAA", "BBB", "CCC")])
    last = []
    for i in range(20):
        t = pd.Timestamp("2026-11-20 09:25") + pd.Timedelta(minutes=i)
        last += [(t, "AAA", 100, 100, 0.0006),             # spike
                 (t, "BBB", 100, 100, 0.0003),             # high but under the absolute bar
                 (t, "CCC", 100, 100.5, 0.00001),          # oracle 50 bp above mark
                 (t, "xyz:NVDA", 100, 99.0, 0.00001)]      # builder market, oracle 100 bp below mark
    ctx(p["tape"], pd.Timestamp("2026-11-20 09:00"), last[:40])
    ctx(p["tape"], pd.Timestamp("2026-11-20 10:00"), last[40:])
    out = tmp_path / "out"
    r = sh.scan(NOW, out, p)
    by = {(e["type"], e["coin"]): e for e in events(out)}
    assert set(by) == {("funding_spike", "AAA"), ("oracle_gap", "CCC"), ("oracle_gap", "xyz:NVDA")}
    assert by[("funding_spike", "AAA")]["size"] == pytest.approx(6.0) and by[("funding_spike", "AAA")]["detail"]["side"] == "longs_pay"
    assert by[("oracle_gap", "CCC")]["size"] == pytest.approx(50.0, abs=0.01) and by[("oracle_gap", "xyz:NVDA")]["detail"]["oracle_above_mark"] is False
    assert r["sources"]["funding"] == 1 and r["sources"]["oracle"] == 2


def test_oracle_dex_links(tmp_path):
    p = P(tmp_path)
    t = pd.Timestamp("2026-11-20 09:30")
    rows = []
    for i in range(12):
        tt = t + pd.Timedelta(minutes=i)
        rows += [(tt, "xyz:NVDA", 100, 99, 0.00001), (tt, "xyz:AMD", 100, 100, 0.00001), (tt, "io:NVDA", 100, 100, 0.00001), (tt, "BTC", 100, 100, 0.00001)]
    ctx(p["tape"], pd.Timestamp("2026-11-20 09:00"), rows)
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    e = events(out)[0]
    assert e["coin"] == "xyz:NVDA" and e["links"]["oracle_dex"] == ["io:NVDA", "xyz:AMD"] and "BTC" not in e["linked"]


def test_liquidation_at_risk_and_realized(tmp_path):
    p = P(tmp_path)
    snap(p["wallet"], pd.Timestamp("2026-11-20 09:00"),
         [wrow("a", "ETH", 1_500_000, liq=96.0), wrow("b", "ETH", 800_000, liq=97.0), wrow("c", "ETH", 5_000_000, liq=50.0), wrow("d", "SOL", -3_000_000, liq=104.0), wrow("e", "BTC", 9e6, liq=96.0)], WC)
    ctx(p["tape"], pd.Timestamp("2026-11-20 09:00"), [(pd.Timestamp("2026-11-20 09:40"), c, 100, 100, 0.00001) for c in ("ETH", "SOL")])
    days = pd.date_range("2026-10-15", "2026-11-20")
    rows = [{"time": d, "coin": "WIF", "daily_notional_liquidated": 100_000.0} for d in days] + [{"time": d, "coin": "BIG", "daily_notional_liquidated": 20_000_000.0} for d in days]
    rows[len(days) - 1]["daily_notional_liquidated"] = 9_000_000.0      # WIF, 90x its norm, on the 20th
    rows[-1]["daily_notional_liquidated"] = 25_000_000.0                # BIG: large but only 1.25x its norm
    pd.DataFrame(rows).to_parquet(p["liquidated"])
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    ev = {(e["coin"], e["detail"]["kind"]): e for e in events(out) if e["type"] == "liquidation_cluster"}
    assert set(ev) == {("ETH", "at_risk"), ("SOL", "at_risk"), ("WIF", "realized_day")}
    assert ev[("ETH", "at_risk")]["size"] == 2_300_000 and ev[("SOL", "at_risk")]["size"] == 3_000_000     # c and BTC are not near liquidation, d is a short 4 % below


def test_notices(tmp_path):
    p = P(tmp_path)
    pd.DataFrame([{"date": pd.Timestamp("2026-11-19"), "released": pd.Timestamp("2026-11-19 12:00"), "kind": "delist", "coin": "1000PEPEUSDT", "title": "Binance Will Delist PEPE on 2026-12-01"},
                  {"date": pd.Timestamp("2026-11-20"), "released": pd.Timestamp("2026-11-20 07:00"), "kind": "tag", "coin": "ACTUSDT", "title": "tag"},
                  {"date": pd.Timestamp("2026-11-10"), "released": pd.Timestamp("2026-11-10 07:00"), "kind": "delist", "coin": "OLDUSDT", "title": "old"}]).to_parquet(p["notices"])
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    assert sorted((e["type"], e["coin"]) for e in events(out)) == [("delisting_notice", "PEPE"), ("monitoring_tag", "ACT")]


def test_gates(tmp_path):
    p = P(tmp_path)
    g = lambda h, rows: (p["gates"] / "binance_gates" / "2026-11-20").mkdir(parents=True, exist_ok=True) or pd.DataFrame(rows).to_parquet(p["gates"] / "binance_gates" / "2026-11-20" / f"{h}.parquet")
    g("08", [{"coin": "AAA", "deposit_all": True, "withdraw_all": True, "network": "x"}, {"coin": "BBB", "deposit_all": True, "withdraw_all": True, "network": "x"}])
    g("09", [{"coin": "AAA", "deposit_all": False, "withdraw_all": True, "network": "x"}, {"coin": "BBB", "deposit_all": True, "withdraw_all": True, "network": "x"}])
    u = p["gates"] / "upbit_flags" / "2026-11-20"
    u.mkdir(parents=True)
    pd.DataFrame([{"market": "KRW-CCC", "warning": False, "deposit_amount_soaring": False}]).to_parquet(u / "08.parquet")
    pd.DataFrame([{"market": "KRW-CCC", "warning": False, "deposit_amount_soaring": True}]).to_parquet(u / "09.parquet")
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    got = {(e["type"], e["coin"]): e["size"] for e in events(out)}
    assert got == {("gate_closed", "AAA"): 1.0, ("exchange_flag", "CCC"): 1.0}


def test_outcome_jump_skips_settlement(tmp_path):
    p = P(tmp_path)
    (p["outcomes"]).mkdir()
    t0 = pd.Timestamp("2026-11-20 10:00")
    rows = []
    for o, perp, mids, exp in ((1, "BTC", (0.50, 0.70), "2026-11-21 08:00"), (2, "ETH", (0.50, 0.55), "2026-11-21 08:00"), (3, "SOL", (0.50, 0.99), "2026-11-20 10:30")):
        for k, m in enumerate(mids):
            rows.append({"ts": t0 + pd.Timedelta(minutes=10 * k), "outcome": o, "bid": m - 0.01, "ask": m + 0.01, "perp": perp, "expiry": pd.Timestamp(exp)})
    pd.DataFrame(rows).to_parquet(p["outcomes"] / "2026-11-20.parquet")
    out = tmp_path / "out"
    sh.scan(NOW, out, p)
    ev = events(out)
    assert [(e["type"], e["coin"]) for e in ev] == [("outcome_jump", "BTC")] and ev[0]["size"] == pytest.approx(0.2)


def test_idempotent_cooldown_and_recent(tmp_path):
    p = P(tmp_path)
    pd.DataFrame([{"date": pd.Timestamp("2026-11-20"), "released": pd.Timestamp("2026-11-20 07:00"), "kind": "delist", "coin": "AAAUSDT", "title": "t"}]).to_parquet(p["notices"])
    out = tmp_path / "out"
    assert sh.scan(NOW, out, p)["new"] == 1
    assert sh.scan(NOW + pd.Timedelta(hours=1), out, p)["new"] == 0               # the same notice, not twice
    snap(p["wallet"], pd.Timestamp("2026-11-20 10:00"), [wrow("a", "SOL", 900_000)], WC)
    snap(p["wallet"], pd.Timestamp("2026-11-20 11:00"), [flat("a")], WC)
    assert sh.scan(NOW + pd.Timedelta(hours=1, minutes=30), out, p)["new"] == 1
    snap(p["wallet"], pd.Timestamp("2026-11-20 12:00"), [wrow("a", "SOL", 900_000)], WC)
    snap(p["wallet"], pd.Timestamp("2026-11-20 13:00"), [flat("a")], WC)
    assert sh.scan(NOW + pd.Timedelta(hours=3, minutes=30), out, p)["new"] == 0     # inside the 6 h cooldown
    got = sh.recent(NOW + pd.Timedelta(hours=4), out=out)
    assert [e["type"] for e in got] == ["skilled_wallet_exit", "delisting_notice"]                   # newest first
    assert sh.recent(NOW + pd.Timedelta(hours=49), out=out)[0]["type"] == "skilled_wallet_exit"       # the first fell out of 48 h (detected 10:20 on the 20th)
    assert len(sh.recent(NOW + pd.Timedelta(hours=49), out=out)) == 1


def test_missing_sources_and_one_failing(tmp_path, monkeypatch):
    p = P(tmp_path)
    out = tmp_path / "out"
    assert sh.scan(NOW, out, p) == {"new": 0, "sources": {k: 0 for k in sh.DETECTORS}}
    assert not out.exists()
    monkeypatch.setitem(sh.DETECTORS, "wallet_book", lambda *a: 1 / 0)
    r = sh.scan(NOW, out, p)
    assert r["sources"]["wallet_book"] == "failed: ZeroDivisionError" and r["sources"]["notices"] == 0


def test_base_symbol():
    assert sh.base_symbol("xyz:NVDA") == "NVDA" and sh.base_symbol("1000PEPE") == "PEPE" and sh.base_symbol("kPEPE", {"PEPE"}) == "PEPE"
    assert sh.base_symbol("KAS", {"KAS", "AS"}) == "KAS"
