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
