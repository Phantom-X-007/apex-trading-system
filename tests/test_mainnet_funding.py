"""The testnet's funding re-priced at mainnet's rates (trading.funding_at_mainnet, refresh_mainnet_rates)."""
import json

import pytest

from apex.app import trading as T

H = 3_600_000
T0 = 1_794_967_200_000                      # an hour start


def pay(t, coin, usdc, rate):
    return {"time": t, "delta": {"type": "funding", "coin": coin, "usdc": str(usdc), "szi": "-1", "fundingRate": str(rate)}}


def test_each_payment_is_scaled_by_mainnet_over_testnet_rate_and_the_rest_kept():
    rates = {"MORPHO": {T0: 0.0000125, T0 + H: -0.00001}, "BTC": {T0: 0.00002}}
    P = [pay(T0 + 42, "MORPHO", -12.0, -0.0015), pay(T0 + H + 9, "MORPHO", -11.0, -0.001), pay(T0 + 50, "BTC", 2.0, 0.0),
         pay(T0 + 60, "ONLYTEST", -5.0, -0.002)]
    R = T.funding_at_mainnet(P, rates_of=lambda c: rates.get(c, {}))
    assert R["testnet"] == pytest.approx(-26.0)
    # MORPHO: -12 * 0.0000125 / -0.0015 = +0.1 ; -11 * -0.00001 / -0.001 = -0.11 ; BTC rate 0 and ONLYTEST unlisted keep their testnet amounts
    assert R["matched"] == 2 and R["matched_mainnet"] == pytest.approx(0.1 - 0.11) and R["matched_testnet"] == pytest.approx(-23.0)
    assert R["at_mainnet"] == pytest.approx(-26.0 + 23.0 + (0.1 - 0.11))
    assert R["unmatched_coins"] == ["BTC", "ONLYTEST"]


def test_rates_are_fetched_from_the_cached_hour_on_and_a_coin_mainnet_lacks_is_asked_again_only_later(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    asked = []

    def info(body):
        asked.append((body["coin"], body["startTime"]))
        if body["coin"] == "GONE":
            return []
        return [{"coin": body["coin"], "fundingRate": "0.0000125", "premium": "0", "time": t} for t in (T0 + 7, T0 + H + 7)
                if t >= body["startTime"]]
    out = T.refresh_mainnet_rates(["BTC", "GONE"], T0, info=info, now_ms=T0 + 3 * H)
    assert out == {"BTC": 2, "GONE": "not on mainnet"} and T.mainnet_rates("BTC") == {T0: 0.0000125, T0 + H: 0.0000125}
    asked.clear()
    T.refresh_mainnet_rates(["BTC", "GONE"], T0, info=info, now_ms=T0 + 3 * H + 60_000)
    assert asked == []                                       # asked a minute ago: not again until MF_RETRY_MS has passed (lane F audit)
    T.refresh_mainnet_rates(["BTC", "GONE"], T0, info=info, now_ms=T0 + 3 * H + T.MF_RETRY_MS + 60_000)
    assert asked == [("BTC", T0 + H + 8)]                    # from the last cached hour on; GONE is not asked again yet
    asked.clear()
    T.refresh_mainnet_rates(["GONE"], T0, info=info, now_ms=T0 + 10 * H)
    assert asked == [("GONE", T0)]


def test_a_failed_read_writes_nothing_wrong(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    out = T.refresh_mainnet_rates(["BTC"], T0, info=lambda b: (_ for _ in ()).throw(OSError("down")), now_ms=T0 + 3 * H)
    assert out == {"BTC": "OSError"} and T.mainnet_rates("BTC") == {}
    assert json.loads((tmp_path / "cache" / T.MFUND_DIR / "BTC.json").read_text())["missing"] is False


def test_the_accounts_positions_at_mainnet_prices():
    A = {"ok": True, "open": [{"coin": "SOL", "side": "long", "qty": 10.0, "mark": 101.0, "upnl": 5.0},
                              {"coin": "WLFI", "side": "short", "qty": 1000.0, "mark": 0.050, "upnl": -2.0},
                              {"coin": "TESTONLY", "side": "long", "qty": 1.0, "mark": 3.0, "upnl": 1.0},
                              {"coin": "USDC spot", "side": "long", "qty": 5.0, "mark": 1.0, "upnl": 0.0}]}
    R = T.account_at_mainnet(A, mids_fn=lambda coins: {"SOL": 100.0, "WLFI": 0.045})
    rows = {r["coin"]: r for r in R["rows"]}
    assert rows["SOL"]["upnl_at_mainnet"] == pytest.approx(5.0 + 10 * (100.0 - 101.0))       # long, mainnet lower: less
    assert rows["WLFI"]["upnl_at_mainnet"] == pytest.approx(-2.0 - 1000 * (0.045 - 0.050))   # short, mainnet lower: more
    assert rows["SOL"]["gap_bp"] == pytest.approx(100.0) and R["not_on_mainnet"] == ["TESTONLY"] and "USDC spot" not in rows
    assert R["open"] == pytest.approx(4.0) and R["open_at_mainnet"] == pytest.approx(-5.0 + 3.0 + 1.0)


def test_no_mainnet_prices_says_so():
    R = T.account_at_mainnet({"ok": True, "open": [{"coin": "SOL", "side": "long", "qty": 1.0, "mark": 1.0, "upnl": 0.0}]},
                             mids_fn=lambda c: (_ for _ in ()).throw(OSError("down")))
    assert R == {"ok": False, "error": "mainnet prices could not be read (OSError)"}


def test_the_same_trades_at_mainnet_prices_reprice_every_step():
    M = 60_000
    t0 = T0
    marks0 = {"SOL": (-2.0, 100.0)}                                        # short 2 at the reset, marked 100 on the testnet
    fills = [{"coin": "SOL", "side": "B", "sz": "1", "px": "98", "time": t0 + 10 * M},          # bought 1 back at the testnet's 98
             {"coin": "ETH", "side": "B", "sz": "1", "px": "2000", "time": t0 + 20 * M},
             {"coin": "ETH", "side": "A", "sz": "1", "px": "2010", "time": t0 + 30 * M}]
    positions = [{"coin": "SOL", "side": "short", "qty": 1.0, "mark": 97.0}]
    mins = {"SOL": [[t0 - M, 101.0], [t0 + 9 * M, 99.0]], "ETH": [[t0 + 19 * M, 2002.0], [t0 + 29 * M, 2009.0]]}
    R = T.trades_at_mainnet(fills, marks0, positions, t0, minutes_of=lambda c: mins.get(c, []), mids={"SOL": 98.5})
    rows = {r["coin"]: r for r in R["rows"]}
    # testnet: SOL -1*97 - (-2*100) - (+1*98) = 5 ; ETH 0 - 0 - (2000 - 2010) = 10
    assert rows["SOL"]["testnet"] == pytest.approx(5.0) and rows["ETH"]["testnet"] == pytest.approx(10.0)
    # mainnet: SOL -1*98.5 - (-2*101) - (1*99) = 4.5 ; ETH -(2002 - 2009) = 7
    assert rows["SOL"]["mainnet"] == pytest.approx(4.5) and rows["ETH"]["mainnet"] == pytest.approx(7.0)
    assert R["matched"] == 2 and R["missing"] == []


def test_a_coin_without_mainnet_minutes_keeps_its_testnet_figure():
    R = T.trades_at_mainnet([{"coin": "ONLYTEST", "side": "B", "sz": "1", "px": "3", "time": T0 + 120_000}], {}, [], T0,
                            minutes_of=lambda c: [], mids={})
    assert R["missing"] == ["ONLYTEST"] and R["mainnet"] == pytest.approx(R["testnet"]) == pytest.approx(-3.0)


def test_minutes_are_fetched_from_the_last_cached_one_on(tmp_path, monkeypatch):
    monkeypatch.setattr(T.D, "APP", tmp_path)
    asked = []

    def info(body):
        r = body["req"]
        asked.append(r["startTime"])
        return [{"t": t, "c": "1.5"} for t in range(r["startTime"], min(r["endTime"], T0 + 10 * 60_000), 60_000)]
    T.refresh_mainnet_minutes(["SOL"], T0, info=info, now_ms=T0 + 10 * 60_000)
    rows = T.D.jload(T._m1_path("SOL"))["rows"]
    assert [r[0] for r in rows] == list(range(T0, T0 + 10 * 60_000, 60_000))
    asked.clear()
    T.refresh_mainnet_minutes(["SOL"], T0, info=info, now_ms=T0 + 12 * 60_000)
    assert asked == [T0 + 10 * 60_000]
