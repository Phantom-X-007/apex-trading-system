import hashlib
import json
from decimal import Decimal, localcontext
from urllib.parse import urlsplit

import pytest

from apex import telemetry_spine as spine


D = Decimal


@pytest.mark.parametrize("interval,rate", [(1, "0.0002"), (4, "0.0008"), (8, "0.0016")])
def test_funding_normalizes_per_interval_and_annualizes(interval, rate):
    result = spine.compute_funding_spreads(
        "0.0003", rate, binance_interval_hours=interval,
        bybit_rate="-0.0004", bybit_interval_hours=4,
    )
    assert result["hl_rate_1h"] == D("0.0003")
    assert result["binance"]["rate_1h"] == D("0.0002")
    assert result["binance"]["spread_bp_h"] == D("1")
    assert result["binance"]["spread_annualized"] == D("0.876")
    assert result["bybit"]["spread_bp_h"] == D("4")
    assert result["bybit"]["spread_annualized"] == D("3.504")


@pytest.mark.parametrize("rate,pinned", [("0.00449999", False), ("0.0045", True), ("-0.005", True)])
def test_cap_pin_preserves_raw_cex_print(rate, pinned):
    result = spine.compute_funding_spreads(rate, "0.048")
    assert result["hl_cap_pin"] is pinned
    assert result["binance"]["rate"] == D("0.048")
    assert result["binance"]["rate_1h"] == D("0.006")


@pytest.mark.parametrize("mid,binance,raw", [("1.0015", "100.15", "15"), ("0.9985", "99.85", "-15")])
def test_basis_removes_pure_quote_currency_dislocation(mid, binance, raw):
    result = spine.compute_basis_adjusted_spread("100", binance, mid)
    assert result["raw_bp"] == result["usdc_usdt_basis_bp"] == D(raw)
    assert result["adjusted_bp"] == D(0)


@pytest.mark.parametrize("invalid", [None, True, "NaN", "Inf", D("-Infinity"), 0, "-1", "0.8999", "1.1001"])
def test_basis_rejects_invalid_mid(invalid):
    with pytest.raises(ValueError):
        spine.compute_basis_adjusted_spread("100", "100", invalid)


@pytest.mark.parametrize("invalid", [True, 0, "-1", "NaN", "Infinity", 0.1])
def test_basis_rejects_invalid_prices_on_either_venue(invalid):
    for prices in ((invalid, "100"), ("100", invalid)):
        with pytest.raises(ValueError):
            spine.compute_basis_adjusted_spread(*prices, "1")


@pytest.mark.parametrize("invalid", [True, "NaN", D("Infinity"), 0.01])
def test_funding_rejects_invalid_rates_and_intervals(invalid):
    with pytest.raises(ValueError):
        spine.compute_funding_spreads(invalid, "0.001")
    with pytest.raises(ValueError):
        spine.compute_funding_spreads("0.001", invalid)
    with pytest.raises(ValueError):
        spine.compute_funding_spreads("0.001", "0.001", binance_interval_hours=invalid)


def asset_contexts(rows):
    return [{"universe": [{"name": name} for name in rows]}, list(rows.values())]


def test_hip3_ranks_absolute_drift_and_marks_only_confirmed_dead_dexes():
    raw = {
        "xyz": asset_contexts({
            "xyz:UP": {"markPx": "101", "oraclePx": "100", "openInterest": "5000"},
            "xyz:BELOW": {"markPx": "100", "oraclePx": "50", "openInterest": "4999.99"},
            "xyz:AT": {"markPx": "100", "oraclePx": "100", "openInterest": "5000"},
            "xyz:BAD_PRICE": {"markPx": "0", "oraclePx": "100", "openInterest": "5000"},
        }),
        "io": asset_contexts({"io:DOWN": {"markPx": "97", "oraclePx": "100", "openInterest": "6000"}}),
        "para": asset_contexts({"para:IDLE": {"openInterest": "0"}}),
    }
    result = spine.scan_hip3_dislocations(raw)
    assert [(row["coin"], row["dislocation_bp"]) for row in result["markets"]] == [
        ("io:DOWN", D("-300")), ("xyz:UP", D("100")), ("xyz:AT", D("0")),
    ]
    assert result["dead_dexes"] == ["para"]
    assert result["errors"][0]["coin"] == "xyz:BAD_PRICE"
    raw["para"][1][0]["openInterest"] = True
    assert spine.scan_hip3_dislocations(raw)["dead_dexes"] == []


@pytest.fixture
def venue_feeds():
    return {
        "hyperliquid": asset_contexts({
            "BTC": {"funding": "0.0045", "markPx": "100"},
            "ETH": {"funding": "0.0001", "markPx": "200"},
        }),
        "xyz": asset_contexts({"xyz:X": {"markPx": "110", "oraclePx": "100", "openInterest": "5000"}}),
        "io": asset_contexts({"io:I": {"openInterest": "0"}}),
        "para": asset_contexts({"para:P": {"openInterest": "0"}}),
        "premiumIndex": [
            {"symbol": "BTCUSDT", "lastFundingRate": "0.024", "markPrice": "100.15"},
            {"symbol": "ETHUSDT", "lastFundingRate": "0.0008", "markPrice": "200.30"},
        ],
        "fundingInfo": [{"symbol": "BTCUSDT", "fundingIntervalHours": 4}],
        "bookTicker": {"symbol": "USDCUSDT", "bidPrice": "1.0014", "askPrice": "1.0016"},
        "tickers": {"retCode": 0, "result": {"list": [
            {"symbol": "BTCUSDT", "fundingRate": "0.0008", "fundingIntervalHour": "4"},
        ]}},
    }


def fake_transports(feeds):
    def read(key):
        value = feeds[key]
        if isinstance(value, Exception):
            raise value
        return value

    def get(url, *, params, timeout):
        key = urlsplit(url).path.rsplit("/", 1)[-1]
        if key == "bookTicker":
            assert params == {"symbol": "USDCUSDT"}
        return read(key)

    def post(url, *, json, timeout):
        assert json["type"] == "metaAndAssetCtxs"
        return read(json.get("dex", "hyperliquid"))

    return get, post


def snapshot(feeds):
    get, post = fake_transports(feeds)
    return spine.build_snapshot(get=get, post=post, now_ms=1234)


def test_snapshot_is_canonical_across_market_order_and_decimal_context(venue_feeds):
    result = snapshot(venue_feeds)
    assert result["schema"] == "apex.telemetry_spine.v1"
    assert result["generated_ms"] == 1234
    assert D(result["usdc_usdt_mid"]) == D("1.0015")
    assert D(result["usdc_usdt_basis_bp"]) == D("15")
    assert result["errors"] == []
    btc, eth = result["funding_spreads"]
    assert (btc["coin"], eth["coin"]) == ("BTC", "ETH")
    assert btc["hl_cap_pin"]
    assert D(btc["binance"]["rate_1h"]) == D("0.006")
    assert D(btc["bybit"]["rate_1h"]) == D("0.0002")
    assert D(eth["binance"]["rate_1h"]) == D("0.0001")
    assert all(D(row["adjusted_bp"]) == 0 for row in result["basis_adjusted_spreads"])
    payload = {key: value for key, value in result.items() if key != "snapshot_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert result["snapshot_sha256"] == hashlib.sha256(canonical).hexdigest()

    venue_feeds["hyperliquid"][0]["universe"].reverse()
    venue_feeds["hyperliquid"][1].reverse()
    venue_feeds["premiumIndex"].reverse()
    with localcontext(prec=3):
        assert snapshot(venue_feeds) == result


def test_snapshot_isolates_funding_schedule_spot_and_hip3_transport_errors(venue_feeds):
    for source in ("fundingInfo", "bookTicker", "io"):
        venue_feeds[source] = TimeoutError("private details must never enter the snapshot")
    result = snapshot(venue_feeds)
    assert {error["source"] for error in result["errors"]} == {
        "binance_funding_info", "binance_spot", "hip3:io",
    }
    assert all(error["error"] == "TimeoutError" for error in result["errors"])
    assert result["usdc_usdt_mid"] is None
    assert result["basis_adjusted_spreads"] == []
    btc, = result["funding_spreads"]
    assert "binance" not in btc
    assert "bybit" in btc
    assert result["hip3_dislocations"]["markets"][0]["coin"] == "xyz:X"
    assert result["hip3_dislocations"]["dead_dexes"] == ["para"]


def test_snapshot_missing_pegged_mid_withholds_only_price_spreads(venue_feeds):
    venue_feeds["bookTicker"]["bidPrice"] = "0"
    result = snapshot(venue_feeds)
    assert result["basis_adjusted_spreads"] == []
    assert result["usdc_usdt_basis_bp"] is None
    assert result["funding_spreads"][0]["binance"]


def test_snapshot_rejects_explicit_bad_interval_without_defaulting_it(venue_feeds):
    venue_feeds["fundingInfo"][0]["fundingIntervalHours"] = False
    result = snapshot(venue_feeds)
    btc, eth = result["funding_spreads"]
    assert "binance" not in btc
    assert "binance" in eth
    assert len(result["basis_adjusted_spreads"]) == 2


def test_cli_writes_complete_snapshot_and_can_disable_bybit(venue_feeds, tmp_path, capsys):
    del venue_feeds["tickers"]
    get, post = fake_transports(venue_feeds)
    path = tmp_path / "state" / "telemetry_spine.json"
    path.parent.mkdir()
    path.write_text("previous snapshot", encoding="utf-8")
    assert spine.main(["--out", str(path), "--no-bybit"], get=get, post=post) == 0
    written = path.read_bytes()
    assert written == capsys.readouterr().out.encode("utf-8")
    result = json.loads(written)
    assert result["errors"] == []
    assert "bybit" not in result["funding_spreads"][0]
    assert list(path.parent.iterdir()) == [path]
    assert spine.PAPER_SHADOW_ONLY is True
    assert spine.LIVE_ORDER_CAPABLE is False
