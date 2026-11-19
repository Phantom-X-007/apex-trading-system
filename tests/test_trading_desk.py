"""Trading desk arithmetic: average-cost closed positions, flips, win rates, and live accounts read from exchange fills."""
from __future__ import annotations

import pytest

from apex.app import trading as T


def test_a_round_trip_closes_with_its_realised_pnl():
    L = T.Ledger("b")
    L.fill("t1", "BTC", 1, 1.0, 100.0)
    L.fill("t2", "BTC", 1, 1.0, 110.0)                   # avg 105
    L.fill("t3", "BTC", -1, 0.5, 120.0)                  # +7.5 realised, still open
    assert not L.closed and L.pos["BTC"]["avg"] == pytest.approx(105.0)
    L.fill("t4", "BTC", -1, 1.5, 90.0)                   # -22.5 on the rest
    c = L.closed[0]
    assert c["pnl"] == pytest.approx(7.5 - 22.5) and c["side"] == "long" and c["opened"] == "t1" and c["closed"] == "t4"
    assert "BTC" not in L.pos


def test_a_flip_closes_one_side_and_opens_the_other():
    L = T.Ledger("b")
    L.fill("t1", "ETH", -1, 2.0, 50.0)
    L.fill("t2", "ETH", 1, 3.0, 40.0)                    # closes the short at +20, opens a 1.0 long at 40
    assert L.closed[0]["pnl"] == pytest.approx(20.0) and L.closed[0]["side"] == "short"
    p = L.open_positions({"ETH": 45.0})[0]
    assert p["side"] == "long" and p["qty"] == pytest.approx(1.0) and p["upnl"] == pytest.approx(5.0)


def test_win_rate_and_profit_factor():
    s = T.stats([{"pnl": 10}, {"pnl": -5}, {"pnl": 5}, {"pnl": -5}])
    assert s["win_rate"] == 0.5 and s["realized"] == 5 and s["profit_factor"] == pytest.approx(1.5)
    assert T.stats([])["win_rate"] is None


def F(t, coin, side, sz, px, start, pnl=0.0, fee=0.1, d="", tid=0):
    return {"time": t, "coin": coin, "side": side, "sz": str(sz), "px": str(px), "startPosition": str(start), "closedPnl": str(pnl), "fee": str(fee), "dir": d, "tid": tid or t}


FILLS = [
    F(1_000, "SOL", "B", 2, 100, 0, d="Open Long"),
    F(2_000, "SOL", "B", 1, 103, 2, d="Open Long"),                       # one position, three coins at 101 avg
    F(9_000_000, "SOL", "A", 1, 105, 3, pnl=4, d="Close Long"),           # hours later, partly closed
    F(9_500_000, "SOL", "A", 2, 99, 2, pnl=-4, d="Close Long"),           # back to zero: one closed position
    F(10_000_000, "XRP", "A", 10, 2, 0, d="Open Short"),
    F(11_000_000, "XRP", "B", 15, 1.9, -10, pnl=1, fee=0.15, d="Short > Long"),   # flip: closes the short, opens 5 long
]


@pytest.fixture
def from_the_start(monkeypatch, tmp_path):
    """Tracking from 1970, so the fixtures' fills (stamped in 1970) are inside every window. Since 2026-11-18 no window reaches back past the
    tracking start (the owner: "all time starts from today along with 24 hr and 7 days")."""
    monkeypatch.setattr(T.D, "APP", tmp_path)
    (tmp_path / "desk.json").write_text('{"testnet_since": "1970-01-01T00:00:00Z"}')


def info_for(fills, funding=(), state=None, mode="default"):
    def info(body):
        k = body["type"]
        if k == "userFillsByTime":
            return [f for f in fills if f["time"] >= body["startTime"]][:2000] if body["startTime"] == 0 else []
        if k == "userFunding":
            return list(funding) if body["startTime"] == 0 else []
        if k == "clearinghouseState":
            return state or {"marginSummary": {"accountValue": "1000"}, "assetPositions": [{"position": {"coin": "XRP", "szi": "5", "entryPx": "1.9", "positionValue": "10", "unrealizedPnl": "0.5"}}]}
        if k == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "20"}, {"coin": "HYPE", "total": "2", "entryNtl": "100"}]}
        if k == "allMids":
            return {"HYPE": "45"}
        if k == "userAbstraction":
            return mode
        if k == "userNonFundingLedgerUpdates":                   # no money moved: a read that answers, not one that fails
            return []
        raise AssertionError(k)
    return info


def test_a_position_closed_over_hours_is_one_closed_position_net_of_all_its_fees(from_the_start):
    out = T.live_account(address="0x" + "b" * 40, info=info_for(FILLS, funding=[{"time": 5_000, "hash": "h", "delta": {"coin": "SOL", "usdc": "0.7"}},
                                                                                {"time": 30_000_000, "hash": "h2", "delta": {"coin": "SOL", "usdc": "9"}}]))
    assert out["ok"]
    sol = [c for c in out["closed"] if c["coin"] == "SOL"]
    assert len(sol) == 1 and sol[0]["entry"] == pytest.approx(101) and sol[0]["qty"] == pytest.approx(3)
    assert sol[0]["pnl"] == pytest.approx(0 - 0.4 + 0.7)                    # gross 0, four fees of 0.10, the funding paid while it was open
    assert sol[0]["funding"] == pytest.approx(0.7)                         # the later payment came after it closed
    xrp = [c for c in out["closed"] if c["coin"] == "XRP"][0]
    assert xrp["side"] == "short" and xrp["pnl"] == pytest.approx(1 - 0.1 - 0.1)   # its opening fee and two-thirds of the flip's fee
    s = out["windows"]["all"]
    assert s["closed"] == 2 and s["funding"] == pytest.approx(9.7) and s["fees"] == pytest.approx(0.65)   # 4 x 0.10 SOL, 0.10 + 0.15 XRP
    assert s["net_realized"] == pytest.approx(1 - 0.65 + 9.7)
    assert out["equity"] == pytest.approx(1020)                            # testnet: the perp account plus spot dollars; faucet HYPE is left out
    assert not any("spot" in p["coin"] for p in out["open"])
    main = T.live_account(address="0x" + "f" * 40, testnet=False, info=info_for(FILLS))
    assert main["equity"] == pytest.approx(1000 + 20 + 90)                 # mainnet: perp plus spot USDC plus HYPE at mid
    assert any(p["coin"] == "HYPE spot" and p["upnl"] == pytest.approx(-10) for p in main["open"]) and main["venue"] == "Hyperliquid mainnet"
    assert out["feed"][0]["coin"] == "XRP" and out["feed"][0]["pnl"] == pytest.approx(1)


def test_fills_are_read_page_by_page_without_repeats(from_the_start):
    many = [F(i, "BTC", "B" if i % 2 == 0 else "A", 1, 100, 0 if i % 2 == 0 else 1, tid=i + 1) for i in range(2500)]

    def info(body):
        if body["type"] == "userFillsByTime":
            return [f for f in many if f["time"] >= body["startTime"]][:2000]
        return info_for([])(body)
    out = T.live_account(address="0x" + "c" * 40, info=info)
    assert out["fills"] == 2500 and out["windows"]["all"]["closed"] == 1250


def test_no_mainnet_address_means_not_connected():
    assert T.live_account(None, testnet=False)["ok"] is False


def test_each_period_counts_only_what_happened_in_it(monkeypatch, from_the_start):
    now_ms = 20_000_000
    monkeypatch.setattr(T.time, "time", lambda: now_ms / 1000)
    out = T.live_account(address="0x" + "d" * 40, info=info_for(FILLS))
    w = out["windows"]
    assert w["all"]["closed"] == 2
    assert w["1d"]["closed"] == 2                                          # both closed within the last day of this clock
    monkeypatch.setattr(T.time, "time", lambda: (now_ms + 3 * 86_400_000) / 1000)
    monkeypatch.setattr(T.D.CACHE, "get", lambda key, ttl, fn, watch=None: fn())   # no cache: recompute at the later clock
    later = T.live_account(address="0x" + "e" * 40, info=info_for(FILLS))
    assert later["windows"]["2d"]["closed"] == 0 and later["windows"]["2d"]["fees"] == 0 and later["windows"]["all"]["closed"] == 2


def test_the_testnet_win_rate_counts_from_its_tracking_start(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    (tmp_path / "desk.json").write_text('{"testnet_since": "1970-01-01T03:00:00Z"}')     # after SOL closed (2.6 h), before XRP (3.1 h)
    monkeypatch.setattr(T.time, "time", lambda: 20_000)                                  # 5.6 h into 1970: the reset was 2.6 h ago, inside every period
    out = T.live_account(address="0x" + "1" * 40, info=info_for(FILLS))
    assert out["track_since"] == "1970-01-01T03:00:00Z"
    assert out["windows"]["track"]["closed"] == 1 and out["stats"]["closed"] == 1
    # 2026-11-18, the owner: after a reset every period starts at the reset. All time, 7 days and 24 hours show what tracking shows
    # (they were reading the whole history: all time said 2 here) until that much time has passed since the reset.
    for k in ("all", "7d", "2d", "1d"):
        w = out["windows"][k]
        assert w["closed"] == 1 and w["fees"] == out["windows"]["track"]["fees"] and w["since"] == "1970-01-01T03:00:00Z", k
    main = T.live_account(address="0x" + "2" * 40, testnet=False, info=info_for(FILLS))
    assert main["stats"]["closed"] == 2                                     # mainnet counts from its first fill


def test_a_unified_account_is_its_spot_dollars_not_perp_plus_spot():
    """2026-11-17: the testnet account moved to Hyperliquid's unified account; perp 811.68 and spot USDC 1,063.13 were one account of 1,063.13."""
    st = {"marginSummary": {"accountValue": "811.68"}, "assetPositions": []}
    def info(body):
        k = body["type"]
        if k == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "1063.13"}, {"coin": "HYPE", "total": "1225"}]}
        return info_for(FILLS, state=st, mode="unifiedAccount")(body)
    out = T.live_account(address="0x" + "7" * 40, info=info)
    assert out["equity"] == pytest.approx(1063.13)


def test_a_second_read_fetches_only_from_an_hour_before_the_newest_record(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)                            # what was read is also kept on disk for the next start
    rows = [{"time": t, "hash": f"h{t}"} for t in (1_000, 2_000, 10_000_000)]
    asked = []
    def info(body):
        asked.append(body["startTime"])
        return [r for r in rows if r["time"] >= body["startTime"]]
    key = lambda r: (r["hash"], r["time"])
    T._KEPT.clear()
    assert len(T._paged(info, "userFunding", "0xa", 500, key, keep=True, testnet=True)) == 3 and asked == [0]
    rows.append({"time": 10_500_000, "hash": "new"})
    out = T._paged(info, "userFunding", "0xa", 500, key, keep=True, testnet=True)
    assert len(out) == 4 and asked[-1] == 10_000_000 - T._OVERLAP_MS     # not from the start again, and no duplicates
    T._KEPT.clear()                                                      # a restart: the kept file answers, and only the tail is read
    asked.clear()
    assert len(T._paged(info, "userFunding", "0xa", 500, key, keep=True, testnet=True)) == 4 and asked == [10_500_000 - T._OVERLAP_MS]


def test_spot_sales_on_the_testnet_are_not_trades(monkeypatch, from_the_start):
    """2026-11-17: the owner sold faucet tokens for dollars (207 spot fills, fee 141.44) and the desk counted the fee as a trading cost."""
    spot = [{"time": 50_000, "coin": "@107", "side": "A", "sz": "10", "px": "70", "startPosition": "0", "closedPnl": "0", "fee": "0.49", "dir": "Sell", "tid": 900},
            {"time": 50_001, "coin": "PURR/USDC", "side": "A", "sz": "5", "px": "1", "startPosition": "0", "closedPnl": "0", "fee": "0.01", "dir": "Sell", "tid": 901}]
    out = T.live_account(address="0x" + "5" * 40, info=info_for(FILLS + spot))
    assert out["windows"]["all"]["fees"] == pytest.approx(0.65) and out["conversions"]["fills"] == 2
    assert out["conversions"]["notional"] == pytest.approx(705) and out["conversions"]["fees"] == pytest.approx(0.50)
    assert not any(f["coin"] in ("@107", "PURR/USDC") for f in out["feed"])
    main = T.live_account(address="0x" + "6" * 40, testnet=False, info=info_for(FILLS + spot))
    assert main["conversions"] is None and main["windows"]["all"]["fees"] == pytest.approx(1.15)   # mainnet trades spot: the hedge


def test_pnl_since_a_reset_is_equity_now_less_the_reset_balance(monkeypatch, tmp_path):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    (tmp_path / "desk.json").write_text('{"testnet_since": "1970-01-01T00:00:01Z", "testnet_baseline_equity": 990.0}', encoding="utf-8")
    out = T.live_account(address="0x" + "4" * 40, info=info_for(FILLS))
    w = out["windows"]["track"]
    assert out["equity"] == pytest.approx(1020) and w["total_pnl"] == pytest.approx(30) and out["curves"]["track"]["src"] == "equity"
    assert w["open_change"] == pytest.approx(30 - w["net_realized"])


def test_the_pnl_curve_uses_the_finest_history_and_the_desks_own_readings():
    hist = {"perpDay": {"pnl": [[0, 0.0], [3_600_000, 10.0], [10_800_000, 40.0]], "value": [], "from": None},
            "perpWeek": {"pnl": [[-500_000_000, 0.0], [10_800_000, 90.0]], "value": [], "from": None}}
    readings = [[7_200_000, 990.0], [9_000_000, 1005.0]]                 # equity read by the desk; equity now is 1,000
    cv = T.pnl_curve(hist, "perp", 7_200_000, 10_800_000, 1000.0, rebuilt=True, readings=readings, readings_from=7_200_000)
    assert cv["src"] == "perpDay" and cv["pnl"][0] == [7_200_000, 0.0]
    assert [round(v, 6) for _, v in cv["pnl"]] == [0.0, 15.0, 10.0] and cv["total"] == pytest.approx(10.0)
    assert [round(v, 6) for _, v in cv["value"]] == [990.0, 1005.0, 1000.0]
    assert T.pnl_curve(hist, "perp", -400_000_000, 10_800_000, 1000.0)["src"] == "perpWeek"   # a period the day history does not reach
    assert T.is_spot("@107") and T.is_spot("HYPE/USDC") and not T.is_spot("xyz:SP500") and not T.is_spot("ETH")


def test_size_limits_reads_the_first_tier_ceiling_of_each_market(monkeypatch):
    """The exchange refuses an order that takes a position past its tier at the leverage set (AVAX on the testnet, 2026-11-17)."""
    meta = {"universe": [{"name": "BTC", "marginTableId": 56}, {"name": "AVAX", "marginTableId": 51}, {"name": "ZRO", "marginTableId": 5}, {"name": "DOGE", "marginTableId": 51}],
            "marginTables": [[56, {"marginTiers": [{"lowerBound": "0.0", "maxLeverage": 40}, {"lowerBound": "150000000.0", "maxLeverage": 20}]}],
                             [51, {"marginTiers": [{"lowerBound": "20000.0", "maxLeverage": 5}, {"lowerBound": "0.0", "maxLeverage": 10}]}],
                             [5, {"marginTiers": [{"lowerBound": "0.0", "maxLeverage": 5}]}]]}
    seen = []
    monkeypatch.setattr(T, "_info", lambda body, testnet=True, timeout=12: seen.append((body, testnet)) or meta)
    assert T.size_limits(["BTC", "AVAX", "ZRO", "NOPE"]) == {"BTC": 150_000_000.0, "AVAX": 20_000.0, "ZRO": None}
    assert seen == [({"type": "meta"}, False)]


def test_testnet_markets_says_where_each_leg_trades_and_what_the_testnets_prices_add(tmp_path, monkeypatch):
    """MORPHO, 2026-11-17: a short showing +$419 on the testnet's own price while mainnet's had not moved."""
    import json
    from apex.app import data as D
    tn = tmp_path / "testnet"
    base = tmp_path / "exec" / "stack_x" / "testnet"
    (base / "shadow").mkdir(parents=True)
    tn.mkdir()
    (tn / "runner.txt").write_text("stack_x\n")
    (tn / "gear.txt").write_text("5\n")
    (base / "shadow" / "paper_venue.json").write_text(json.dumps({"qty": {"BTC": -0.2, "TRX": 1000.0, "HYPE": -10.0, "ZRO": -100.0, "OLD": 0.0}, "px": {"BTC": 60000.0, "TRX": 0.3, "HYPE": 40.0, "ZRO": 2.0}}))
    (base / "no_book.json").write_text("{}")
    monkeypatch.setattr(D, "TESTNET", tn)
    monkeypatch.setattr(D, "EXEC", tmp_path / "exec")
    monkeypatch.setattr(D, "runner_dir", lambda name: tmp_path / "exec" / name)
    monkeypatch.setattr(D.CACHE, "get", lambda key, ttl, build, watch=None: build())
    monkeypatch.setattr(T, "live_account", lambda *a, **k: {"ok": True, "open": [
        {"coin": "MORPHO", "side": "short", "qty": 1000.0, "value": 1700.0, "mark": 1.70, "upnl": 60.0, "lev": 5},
        {"coin": "ETH", "side": "long", "qty": 10.0, "value": 20000.0, "mark": 2000.0, "upnl": 5.0, "lev": 20}]})

    def info(body, testnet=True, timeout=12):
        if body["type"] == "meta":
            return {"universe": [{"name": "MORPHO"}, {"name": "ETH"}, {"name": "BTC"}, {"name": "HYPE", "onlyIsolated": True}, {"name": "ZRO", "marginMode": "strictIsolated"}]}
        return ({"MORPHO": "1.70", "ETH": "2000", "BTC": "60100", "HYPE": "60", "ZRO": "2"} if testnet else
                {"MORPHO": "1.76", "ETH": "1998", "BTC": "60000", "TRX": "0.3", "HYPE": "40", "ZRO": "2"})
    monkeypatch.setattr(T, "_info", info)
    monkeypatch.setattr(T, "book_depth", lambda coins, testnet=True, band=T.DEPTH_BAND: {c: {"bid_usd": 4000.0, "ask_usd": 5000.0, "spread_bp": 10.0} for c in coins})
    (tmp_path / "exec" / "stack_x" / "testnet_fills.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"t": "2026-11-17T05:00:00+00:00", "kind": "perp", "ok": True, "side": 1, "filled": 10.0, "avg_px": 101.0, "mid": 100.0, "fee": 0.5},
        {"t": "2026-11-17T05:01:00+00:00", "kind": "perp", "ok": True, "side": -1, "filled": 10.0, "avg_px": 99.5, "mid": 100.0, "fee": 0.5},
        {"t": "2026-11-17T05:02:00+00:00", "kind": "perp", "ok": False, "side": 1, "filled": 0.0, "avg_px": None, "mid": 100.0, "error": "x"},
        {"t": "2026-11-16T05:00:00+00:00", "kind": "perp", "ok": True, "side": 1, "filled": 10.0, "avg_px": 150.0, "mid": 100.0, "fee": 9.0}]) + "\n")
    monkeypatch.setattr(T, "track_since", lambda testnet: "2026-11-17T04:32:00Z")
    M = T.testnet_markets()
    assert M["costs"]["fills"] == 2 and M["costs"]["fees"] == pytest.approx(1.0) and M["costs"]["slippage"] == pytest.approx(10.0 + 5.0)   # paid above the mid, sold below it
    rows = {r["coin"]: r for r in M["rows"]}
    assert M["ok"] and M["real"]["legs"] == 2 and M["simulated"]["legs"] == 4 and "OLD" not in rows
    assert rows["MORPHO"]["price_effect"] == pytest.approx(-1000.0 * (1.70 - 1.76))          # the short gains 60 only on the testnet's price
    assert rows["ETH"]["price_effect"] == pytest.approx(10.0 * 2.0) and M["real"]["price_effect"] == pytest.approx(80.0)
    assert rows["ETH"]["usd_1x"] == pytest.approx(4000.0) and rows["ETH"]["fits_gear"] == pytest.approx(1.0)   # $4,000 a side takes the leg once, not five times
    assert rows["TRX"]["why"] == "not listed on the testnet" and rows["HYPE"]["why"].startswith("the hedge")
    assert rows["ZRO"]["why"] == "isolated margin only: kept simulated" and rows["BTC"]["why"] == "its book holds less than half the leg at 5x"
    assert M["by_gear"][1]["legs"] == 2 and M["by_gear"][5]["legs"] == 1                       # MORPHO (340 a leg) fits at 5x; ETH only at 1x; BTC at none


def test_a_reset_with_positions_held_counts_them_from_their_marks_then():
    """Owner, 2026-11-17: "reset the performance data and win rate". A position held across the reset is counted as if opened at its
    mark then; the exchange's closed P&L (from the original entry) would carry gains and losses from before."""
    t0 = 1_000_000
    fills = [F(t0 - 500, "BTC", "B", 1.0, 100.0, 0.0, fee=0.1),                         # before the reset: long 1 at 100
             F(t0 + 100, "BTC", "A", 1.0, 130.0, 1.0, pnl=30.0, fee=0.2),             # closed after it at 130: the exchange says +30
             F(t0 + 200, "ETH", "A", 2.0, 50.0, 0.0, fee=0.1),                        # opened and closed after the reset
             F(t0 + 300, "ETH", "B", 2.0, 45.0, -2.0, pnl=10.0, fee=0.1),
             F(t0 + 400, "SOL", "B", 1.0, 20.0, 3.0, fee=0.05)]                       # added to a held SOL long
    ep = T.episodes(fills, "b", rebase={"BTC": (1.0, 120.0), "SOL": (3.0, 10.0)}, rebase_ms=t0)
    cl = {c["coin"]: c for c in ep["closed"]}
    assert cl["BTC"]["pnl"] == pytest.approx(10.0 - 0.2) and cl["BTC"]["carried_in"]       # 120 -> 130, not 100 -> 130
    assert cl["ETH"]["pnl"] == pytest.approx(10.0 - 0.2)
    assert ep["open_episodes"]["SOL"]["avg"] == pytest.approx((3 * 10.0 + 20.0) / 4)
    plain = T.episodes(fills, "b")                                                        # without a reset, as before
    assert {c["coin"]: c for c in plain["closed"]}["BTC"]["pnl"] == pytest.approx(30.0 - 0.3)


def test_after_a_reset_with_positions_held_the_open_pnl_shown_is_counted_from_the_reset(monkeypatch, tmp_path):
    """2026-11-18, the owner: the open P&L tile said +$120 (from each position's original entry) beside "open positions -$468" (since
    the reset). A position held across a reset is shown from its mark at the reset, as P&L by market already counted it; the exchange's
    own figure from the original entry is kept beside it."""
    monkeypatch.setattr(T.D, "APP", tmp_path)
    monkeypatch.setattr(T.time, "time", lambda: 20_000)
    monkeypatch.setattr(T.D.CACHE, "get", lambda key, ttl, fn, watch=None: fn())          # no cache: this clock is in 1970
    (tmp_path / "desk.json").write_text('{"testnet_since": "1970-01-01T03:00:00Z", "testnet_baseline_equity": 1000, "testnet_baseline_positions": {"XRP": [5, 2.0]}}')
    state = {"marginSummary": {"accountValue": "1000"}, "assetPositions": [{"position": {"coin": "XRP", "szi": "5", "entryPx": "1.5", "positionValue": "9", "unrealizedPnl": "1.5"}}]}
    out = T.live_account(address="0x" + "7" * 40, info=info_for([F(1_000, "XRP", "B", 5, 1.5, 0, d="Open Long")], state=state))
    p = out["open"][0]
    assert p["upnl"] == pytest.approx(-1.0)                                  # 5 x (1.80 now - 2.00 at the reset); from the original 1.50 it reads +1.50
    assert p["coin"] == "XRP" and p["upnl_entry"] == pytest.approx(1.5) and p["entry"] == pytest.approx(2.0)
    assert p["upnl"] == pytest.approx(5 * (p["mark"] - 2.0)) and out["upnl"] == pytest.approx(p["upnl"])
    assert sum(r["open"] for r in out["by_coin"]) == pytest.approx(out["upnl"])       # the tile, the table and P&L by market are one figure
