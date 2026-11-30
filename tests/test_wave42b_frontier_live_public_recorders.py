"""Lane A Wave 42-B public response and append-only journal fixtures."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from urllib.error import HTTPError

import pytest

from apex import live_public_recorders_frontier as frontier
from apex import live_recorders_suite as suite
from apex import weather_markets
from apex.prediction_weather_live_edge import _assert_viewer_safe

NOW = suite.SAMPLE_RECEIPT_TS_MS
HOUR = 3_600_000
DAY = 24 * HOUR


def _fixture(overrides=None):
    data = {}
    for asset, spot in (("BTC", 100_000), ("ETH", 10_000)):
        data[(frontier.DERIBIT_INDEX_URL, asset.lower() + "_usd")] = {"result": {"index_price": spot}}
        chain = []
        for tenor, vol in (("4DEC26", 60), ("11DEC26", 65), ("25DEC26", 72)):
            for strike, side, iv, bid, ask in (
                (spot, "C", vol, "0.05", "0.06"),
                (spot * 9 // 10, "P", vol + 5, "0.009", "0.010"),
                (spot * 11 // 10, "C", vol - 3, "0.010", "0.011"),
                (spot * 85 // 100, "P", vol + 99, None, "0.0001"),
            ):
                chain.append({"instrument_name": f"{asset}-{tenor}-{strike}-{side}", "mark_iv": iv,
                              "bid_price": bid, "ask_price": ask, "creation_timestamp": NOW - 100})
        data[(suite.DERIBIT_BOOK_SUMMARY_URL, asset)] = {"result": chain}
    data[suite.DEFILLAMA_YIELDS_URL] = """{"data":[
        {"pool":"qualified","project":"aave-v3","symbol":"USDC","chain":"Ethereum","tvlUsd":5000000,"apy":4.12345},
        {"pool":"small","project":"aave-v3","symbol":"WETH","chain":"Ethereum","tvlUsd":4999999,"apy":99},
        {"pool":"wrong","project":"unknown","symbol":"SUSDE","chain":"Ethereum","tvlUsd":10000000,"apy":99},
        {"pool":"pt","project":"pendle-v2","symbol":"SUSDE","chain":"Ethereum","poolMeta":"For buying PT-sUSDe-25DEC2026","tvlUsd":6000000,"apy":7},
        {"pool":"lp","project":"pendle-v2","symbol":"SUSDE","chain":"Ethereum","poolMeta":"For LP | Maturity 25DEC2026","tvlUsd":9000000,"apy":79}
    ]}"""
    for chain, token in ((1, "1"), (42161, "2")):
        address = "0x" + token * 40
        data[frontier.PENDLE_ACTIVE_URL.format(chain=chain)] = {"markets": [
            {"address": address, "name": "sUSDe", "expiry": "2026-12-25T00:00:00.000Z",
             "details": {"impliedApy": "0.0801", "liquidity": "6000000"}}
        ]}
        data[(frontier.PENDLE_DETAILS_URL, chain)] = {"results": [
            {"address": address, "chainId": chain, "details": {"underlyingApy": "0.0567", "totalTvl": "7100000"}}
        ]}
    data[suite.HL_INFO_URL] = {
        "vaultAddress": frontier.HLP_ADDRESS, "leader": "0x" + "9" * 40, "apr": Decimal(".07555"),
        "portfolio": [["day", {"accountValueHistory": [[NOW - 1000, "12345678.123456789"]]}]],
        "description": "https://upstream.example/private C:\\Users\\someone\\report",
    }
    data[suite.DEFILLAMA_STABLECOINS_URL] = {"peggedAssets": [
        {"id": identifier, "symbol": asset, "pegType": "peggedUSD", "price": price}
        for (asset, identifier), price in zip(
            (("USDC", "2"), ("USDT", "1"), ("USDe", "146"), ("USDS", "209"), ("DAI", "5"), ("FDUSD", "119")),
            ("0.9975", "1", "1.0025", "1.0001", "0.998", "0.99625"),
        )
    ] + [{"id": "31", "symbol": "USDS", "price": "0.01"}]}
    data[suite.UPBIT_TICKER_URL] = [
        {"market": "KRW-BTC", "trade_price": 130_260_000, "trade_timestamp": NOW - 200},
        {"market": "KRW-USDT", "trade_price": 1300, "trade_timestamp": NOW - 300},
    ]
    data[frontier.COINBASE_BTC_USD_URL] = {"data": {"base": "BTC", "currency": "USD", "amount": "100000"}}
    data[suite.BINANCE_SPOT_TICKER_URL] = {"symbol": "BTCUSDT", "price": "100000"}
    data.update(overrides or {})

    def transport(url, params, timeout):
        assert 0 < timeout <= 8
        keys = {
            frontier.DERIBIT_INDEX_URL: "index_name",
            suite.DERIBIT_BOOK_SUMMARY_URL: "currency",
            frontier.PENDLE_DETAILS_URL: "chainId",
        }
        if url == suite.HL_INFO_URL:
            assert params == {"type": "vaultDetails", "vaultAddress": frontier.HLP_ADDRESS}
        key = (url, params[keys[url]]) if url in keys else url
        value = data.get(key)
        if isinstance(value, Exception):
            raise value
        if value is None:
            return suite.build_sample_transport(NOW)(url, params, timeout)
        return deepcopy(value)
    return transport


def _call(recorder, tmp, transport=None, now=NOW, *, dry_run=False, **kwargs):
    return recorder(transport=transport or _fixture(), clock=lambda: now,
                    out_dir=tmp / "state", data_dir=tmp / "data" / "recorders",
                    dry_run=dry_run, **kwargs)


def _wire(doc):
    raw = json.dumps(doc, allow_nan=False)
    json.loads(raw, parse_float=lambda _: pytest.fail("Raw float on the wire"))
    _assert_viewer_safe(doc)
    assert not any(token in raw for token in ("https://", "0x", "Users"))
    return raw


def test_deribit_exact_surface_and_append_idempotency(tmp_path):
    result = _call(frontier.record_deribit_options_surface, tmp_path)
    assert result["status"] == "OK"
    snapshot = result["snapshot"]
    assert snapshot["schema"] == "apex.deribit_options_live.v1"
    assert snapshot["source_clock_ms"] == NOW - 100 and snapshot["clock_skew_ms"] == 100
    assert set(snapshot["currencies"]) == {"BTC", "ETH"}
    btc = snapshot["currencies"]["BTC"]
    assert btc["instrument_count"] == 12
    assert btc["atm_term_structure"]["front"]["atm_iv_pct"] == "60"
    assert btc["atm_term_structure"]["mid"]["atm_iv_pct"] == "65"
    assert btc["atm_term_structure"]["back"]["atm_iv_pct"] == "72"
    assert btc["term_slope_iv_points"] == "12"
    assert btc["skew_25d_proxy_iv_points"] == "8"
    put = btc["cheapest_liquid_otm_put"]
    assert put["strike_usd"] == "90000" and put["ask_premium_usd"] == "1000"
    assert Decimal(put["spread_bps"]).quantize(Decimal(".001")) == Decimal("1052.632")
    assert put["instrument"] == "BTC-25DEC26-90000-P"
    expected_drag = Decimal(100 * 365 * DAY) / (put["expiry_ts_ms"] - NOW)
    assert Decimal(put["annualized_wing_drag_bps"]).quantize(Decimal(".0001")) == expected_drag.quantize(Decimal(".0001"))
    assert frontier.verify_frontier_recorder_snapshot(snapshot)
    assert frontier.verify_frontier_recorder_record(result["manifest"])
    _wire(result["manifest"])
    tape = tmp_path / "data" / "recorders" / "deribit_options_surface.jsonl"
    assert json.loads(tape.read_text(encoding="utf-8"))["payload"] == snapshot
    assert not _call(frontier.record_deribit_options_surface, tmp_path)["jsonl_appended"]
    assert _call(frontier.record_deribit_options_surface, tmp_path, now=NOW + 1000)["jsonl_appended"]
    assert len(tape.read_text(encoding="utf-8").splitlines()) == 2
    tampered = deepcopy(snapshot)
    tampered["currencies"]["BTC"]["chain"][0]["bid"] = "1"
    assert not frontier.verify_frontier_recorder_snapshot(tampered)


@pytest.mark.parametrize("bad", ["", b"{", b'{"result":[NaN]}', b'{"result":[Infinity]}', {"result": []},
                                 {"result": [{"mark_iv": float("inf")}]},
                                 HTTPError("https://example.invalid", 500, "server", {}, None)])
def test_bad_option_feeds_fail_closed_without_clobber(tmp_path, bad):
    good = _call(frontier.record_deribit_options_surface, tmp_path)
    bad_transport = _fixture({(suite.DERIBIT_BOOK_SUMMARY_URL, asset): bad for asset in ("BTC", "ETH")})
    result = _call(frontier.record_deribit_options_surface, tmp_path, bad_transport, NOW + 1000)
    assert result["status"] == "DEGRADED" and result["snapshot"] is None
    assert result["action"] == "preserved_last_valid" and not result["jsonl_appended"]
    saved = json.loads((tmp_path / "state" / "deribit_options_live.json").read_text(encoding="utf-8"))
    assert saved == good["snapshot"]
    _wire(result["manifest"])


def test_defi_public_join_filters_haircuts_and_chain_timeout(tmp_path):
    transport = _fixture({frontier.PENDLE_ACTIVE_URL.format(chain=42161): TimeoutError("private path")})
    result = _call(frontier.record_defi_fixed_and_vault_yields, tmp_path, transport)
    snapshot = result["snapshot"]
    assert result["status"] == "PARTIAL"
    assert result["errors"] == [{"source": "pendle_42161", "code": "TIMEOUT"}]
    rows = snapshot["ranked_measured_yields"]
    assert len(rows) == 4
    aave = next(row for row in rows if row["provider"] == "aave-v3")
    assert aave["measured_yield_bps"] == "412.345" and aave["net_measured_yield_bps"] == "362.345"
    assert snapshot["f05_spread_summary"] == {"market_count": 1, "measured_spread_count": 1,
                                             "median_fixed_vs_floating_bps": "234"}
    assert snapshot["pendle_markets"][0]["pt_implied_fixed_apy_pct"] == "8.01"
    assert snapshot["pendle_markets"][0]["underlying_floating_apy_pct"] == "5.67"
    assert Decimal(snapshot["pendle_markets"][0]["days_to_maturity"]) > 25
    assert snapshot["hyperliquid_hlp_vault"] == {"apr_pct": "7.555", "tvl_usd": "12345678.123456789",
                                               "vault": "hyperliquid_hlp_vault"}
    assert frontier.verify_frontier_recorder_snapshot(snapshot)
    _wire(result["manifest"])
    assert (tmp_path / "data" / "recorders" / "defi_yields_pendle.jsonl").is_file()


def test_defi_never_substitutes_aggregated_yield_for_floating(tmp_path):
    transport = _fixture({(frontier.PENDLE_DETAILS_URL, 1): '{"results":[NaN]}'})
    result = _call(frontier.record_defi_fixed_and_vault_yields, tmp_path, transport, dry_run=True)
    snapshot = result["snapshot"]
    one = next(row for row in snapshot["pendle_markets"] if row["chain_id"] == 1)
    assert result["status"] == "PARTIAL" and one["fixed_vs_floating_spread_bps"] is None
    assert snapshot["f05_spread_summary"]["measured_spread_count"] == 1
    assert not (tmp_path / "state").exists()


def test_stablecoins_boundary_and_upbit_cross(tmp_path):
    result = _call(frontier.record_stable_depeg_and_kimchi_episodes, tmp_path)
    snapshot = result["snapshot"]
    assert result["status"] == "OK"
    assert snapshot["depeg_assets"] == ["FDUSD", "USDC", "USDe"]
    assert snapshot["kimchi"]["premium_bps"] == "20"
    assert snapshot["kimchi"]["implied_krw_per_usd"] == "1300"
    pegs = {row["asset"]: row["peg_deviation_bps"] for row in snapshot["stablecoins"]}
    assert pegs == {"DAI": "-20", "FDUSD": "-37.5", "USDC": "-25", "USDS": "1", "USDT": "0", "USDe": "25"}
    assert frontier.verify_frontier_recorder_record(result["manifest"])
    _wire(snapshot)
    assert (tmp_path / "data" / "recorders" / "stable_depeg_kimchi_episodes.jsonl").is_file()


def test_stable_reference_fallbacks_require_usable_data(tmp_path):
    transport = _fixture({frontier.COINBASE_BTC_USD_URL: b"not json"})
    result = _call(frontier.record_stable_depeg_and_kimchi_episodes, tmp_path, transport, dry_run=True)
    assert result["snapshot"]["kimchi"]["reference"] == "binance_btc_usdt"
    state = tmp_path / "state"
    state.mkdir()
    offline = {"schema": "apex.venue_measurements_live.v1", "upbit_kimchi": {
        "available": True, "data_origin": "live_public",
        "hour_utc": datetime.fromtimestamp((NOW - HOUR) // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "premium_bp": "12.75",
    }}
    offline["snapshot_sha256"] = suite.sha256_canonical(offline)
    saved = state / "venue_measurements.json"
    saved.write_text(json.dumps(offline), encoding="utf-8")
    fails = _fixture({suite.UPBIT_TICKER_URL: TimeoutError()})
    result = _call(frontier.record_stable_depeg_and_kimchi_episodes, tmp_path, fails, dry_run=True)
    assert result["snapshot"]["kimchi"]["premium_bps"] == "12.75"
    offline["upbit_kimchi"]["premium_bp"] = "1275"
    saved.write_text(json.dumps(offline), encoding="utf-8")
    result = _call(frontier.record_stable_depeg_and_kimchi_episodes, tmp_path, fails, dry_run=True)
    assert result["snapshot"]["kimchi"] is None
    assert result["errors"][-1]["code"] == "UNVERIFIED_VENUE_MEASUREMENTS"


def _save_weather(tmp_path, *, now=NOW, probs=("0.8", "0.3"), venue="polymarket"):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    ids = ("101", "102") if venue == "polymarket" else ("KXHIGHNY-26NOV30-T70", "KXHIGHNY-26NOV30-T71")
    group = {"market_id": "ny_high", "venue": venue, "target_date_utc": "2026-11-30",
             "decision_ts_ms": now, "settlement_ts_ms": NOW + DAY,
             "bucket_evaluations": [{
                 "bucket_id": label, "p_ens": probability, "yes_ask": quote,
             } for label, probability, quote in zip(ids, probs, ("0.7", "0.35"))]}
    group["snapshot_sha256"] = weather_markets._sha256_canonical(group)
    doc = {"schema": "apex.weather_markets.i2.v1", "decision_ts_ms": now, "markets": [group]}
    doc["snapshot_sha256"] = weather_markets._sha256_canonical(doc)
    (state / "weather_markets.json").write_text(json.dumps(doc), encoding="utf-8")


def test_weather_journal_hour_dedup_and_official_calibration(tmp_path):
    _save_weather(tmp_path)
    first = _call(frontier.record_prediction_weather_calibration, tmp_path)
    assert first["status"] == "OK" and first["jsonl_appended_count"] == 2
    assert first["snapshot"]["resolved_count"] == 0 and first["snapshot"]["brier_score"] is None
    assert not _call(frontier.record_prediction_weather_calibration, tmp_path, now=NOW + 1)["jsonl_appended"]
    _save_weather(tmp_path, now=NOW + HOUR, probs=("0.99", "0.01"))
    assert _call(frontier.record_prediction_weather_calibration, tmp_path, now=NOW + HOUR)["jsonl_appended_count"] == 2

    def resolved(url, params, timeout):
        if url == frontier.POLYMARKET_RESOLUTION_URL and params.get("closed") == "true":
            assert params["id"] == ["101", "102"]
            return [
                {"id": 101, "closed": True, "umaResolutionStatus": "resolved", "outcomes": '["Yes","No"]',
                 "outcomePrices": '["1","0"]'},
                {"id": 102, "closed": True, "umaResolutionStatus": "resolved", "outcomes": '["No","Yes"]',
                 "outcomePrices": '["1","0"]'},
            ]
        raise TimeoutError()

    now = NOW + DAY
    second = _call(frontier.record_prediction_weather_calibration, tmp_path, resolved, now)
    assert second["jsonl_appended_count"] == 2
    doc = second["snapshot"]
    assert doc["forecast_count"] == 4 and doc["resolved_count"] == 2 and doc["open_count"] == 0
    assert doc["brier_score"] == "0.065" and doc["ece"] == "0.25"
    assert Decimal(doc["log_loss"]).quantize(Decimal(".000001")) == Decimal(".289909")
    assert doc["predicted_edge_bps"] == "250" and doc["realized_edge_bps"] == "-250"
    assert [row["resolution_status"] for row in doc["markets"]] == ["RESOLVED_YES", "RESOLVED_NO"]
    assert frontier.verify_frontier_recorder_snapshot(doc)
    _wire(doc)
    tape = tmp_path / "data" / "recorders" / "prediction_weather_resolutions.jsonl"
    saved = tape.read_bytes()
    assert all(frontier.verify_frontier_recorder_record(json.loads(row)) for row in saved.splitlines())
    assert not _call(frontier.record_prediction_weather_calibration, tmp_path, resolved, now)["jsonl_appended"]
    assert tape.read_bytes() == saved


def test_weather_waits_for_final_kalshi_result_and_refuses_torn_journal(tmp_path):
    _save_weather(tmp_path, venue="kalshi")
    _call(frontier.record_prediction_weather_calibration, tmp_path)
    final = False

    def resolve(url, params, timeout):
        if url == frontier.KALSHI_RESOLUTION_URL and params.get("tickers"):
            a, b = params["tickers"].split(",")
            return {"markets": [{"ticker": a, "status": "finalized" if final else "closed", "result": "yes"},
                                {"ticker": b, "status": "closed", "result": "no"}]}
        raise TimeoutError()

    waiting = _call(frontier.record_prediction_weather_calibration, tmp_path, resolve, NOW + DAY)
    assert waiting["snapshot"]["resolved_count"] == 0
    final = True
    settled = _call(frontier.record_prediction_weather_calibration, tmp_path, resolve, NOW + DAY)
    assert settled["snapshot"]["resolved_count"] == 1
    tape = tmp_path / "data" / "recorders" / "prediction_weather_resolutions.jsonl"
    with tape.open("ab") as handle:
        handle.write(b'{"torn":')
    result = _call(frontier.record_prediction_weather_calibration, tmp_path, resolve, NOW + DAY)
    assert result["status"] == "DEGRADED" and result["action"] == "preserved_last_valid"


def test_weather_fallback_and_unified_dry_run(tmp_path):
    result = _call(frontier.record_all_frontier_public_feeds, tmp_path, dry_run=True)
    assert set(result) == {"deribit", "defi", "weather", "stable"}
    for result_row in result.values():
        assert result_row["action"] == "dry_run" and not result_row["jsonl_appended"]
        assert frontier.verify_frontier_recorder_snapshot(result_row["snapshot"])
    assert "live_weather_markets" in result["weather"]["snapshot"]["sources"]
    assert not (tmp_path / "data").exists() and not (tmp_path / "state").exists()


@pytest.mark.parametrize(("fail", "expected"), [
    (suite.RecorderError("HTTP_402", "payment required"), "UNAVAILABLE_HTTP_402"),
    (HTTPError("https://api.llama.fi/emissions", 402, "payment required", {}, None), "UNAVAILABLE_HTTP_402"),
    (suite.RecorderError("TIMEOUT", "socket timed out"), "UNAVAILABLE_TIMEOUT"),
    (TimeoutError("shared budget expired"), "UNAVAILABLE_TIMEOUT"),
])
def test_g2_optional_emissions_runs_after_core_and_does_not_invalidate(fail, expected):
    calls = []
    base = suite.build_sample_transport(NOW)

    def transport(url, params, timeout):
        calls.append((url, timeout))
        if url == suite.DEFILLAMA_EMISSIONS_URL:
            raise fail
        return base(url, params, timeout)

    result = suite.record_ground_truth_and_flows(transport=transport, clock=lambda: NOW,
                                                 timeout_s=8, out_dir=None, data_dir=None, dry_run=True)
    assert calls[-1] == (suite.DEFILLAMA_EMISSIONS_URL, 2)
    assert result["valid"] and result["emissions_source_status"] == expected
    assert result["snapshot"]["summary"]["h13_korea_premium_count"] > 0
    assert not result["errors"] and result["warnings"][0]["source"] == "defillama_emissions"
    assert suite.verify_ground_truth_flows_snapshot(result["snapshot"])


@pytest.mark.parametrize("unsafe", ["https://private.example", "0x" + "b" * 40, r"C:\Users\secret\file"])
def test_frontier_verifier_rejects_resealed_viewer_unsafe_values(tmp_path, unsafe):
    result = _call(frontier.record_stable_depeg_and_kimchi_episodes, tmp_path, dry_run=True)
    snapshot = result["snapshot"]
    snapshot.pop("snapshot_sha256")
    snapshot["untrusted_metadata"] = unsafe
    snapshot["snapshot_sha256"] = suite.sha256_canonical(snapshot)
    assert not frontier.verify_frontier_recorder_snapshot(snapshot)


def test_weather_fixture_provenance_is_rejected_before_live_fallback(tmp_path):
    _save_weather(tmp_path)
    directory = tmp_path / "state"
    digest = hashlib.sha256((directory / "weather_markets.json").read_bytes()).hexdigest()
    sidecar = {"schema": "apex.intel_snapshot_provenance.v1", "feeds": {
        "weather_markets": {"origin": "offline_fixture", "wire_sha256": digest},
    }}
    (directory / "intel_snapshot_provenance.json").write_text(json.dumps(sidecar), encoding="utf-8")
    outcome = _call(frontier.record_prediction_weather_calibration, tmp_path, dry_run=True)
    assert set(outcome["snapshot"]["sources"]) == {"live_weather_markets"}
