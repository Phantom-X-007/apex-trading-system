"""Wave 35-E regressions: live-public feed parity, stale/empty/offline elimination, false-DEFCON root cause.

Zero sockets: every transport below is a fake. Each test pins one diagnosed root cause:
  1. mm_quoting: a real (irrational) print-price stddev made every live market INVALID_BOOK.
  2. telemetry_spine: fapi.binance.com unreachable here -> allowlisted Bybit v5 + OKX v5 fallback.
  3. i2_weather_markets: one unmatched listed market failed the whole live run.
  4. intel roll-up: offline red-team fixtures escalated a live-public summary to DEFCON_1.
  5. tuesday_golive: never refreshed by any intel refresh.
"""
import copy
import json
import pickle
import urllib.error
from decimal import Decimal
from pathlib import Path

import pytest

from apex import live_public_feeds as lpf
from apex import live_recorders_suite as rec
from apex import mm_quoting_engine as mm
from apex import telemetry_spine as spine
from apex import tuesday_golive_preflight as golive
from apex.intel_aggregator import (
    LIVE_CORE_FEEDS,
    SIMULATED,
    SnapshotSet,
    aggregate_institutional_intel,
    verify_intel_summary,
)
from scripts import refresh_all_intel as refresh
from tests.test_intel_aggregator import resign
from tests.test_live_public_feeds import NOW as FEED_NOW
from tests.test_live_public_feeds import PRICES, Clock, FakeNet, hl, institutional_routes, raw

NOW = 1_800_000_000_000
D = Decimal


# --- 1. mm_quoting -----------------------------------------------------------------------------------


def _irrational_tape(coin, price):
    step = D(1) if coin == "BTC" else D("0.01")
    # Offsets 0,1,3,0,2,7 give variance 209/36 * step^2: sqrt is irrational, as on any live tape.
    return [{"coin": coin, "px": str(price + k * step), "sz": "500", "side": side,
             "time": FEED_NOW - 2_000 + i, "tid": 100 + i}
            for i, (k, side) in enumerate(zip((0, 1, 3, 0, 2, 7), "BABABA"))]


def test_mm_quoting_live_tape_with_irrational_volatility_is_valid_and_honest():
    routes = institutional_routes()
    for coin, price in PRICES.items():
        routes[hl({"type": "recentTrades", "coin": coin})] = raw(_irrational_tape(coin, price))
    result = lpf.fetch_mm_quoting_snapshot(transport=FakeNet(routes), clock=Clock())
    assert result.valid and mm.verify_mm_quoting_snapshot(result.snapshot)
    assert {row["venue"] for row in result.snapshot["markets"]} == {"hyperliquid"}
    assert "OFFLINE" not in json.dumps(result.snapshot)
    assert all(row["pull_reason"] != "INVALID_BOOK" and row["oracle_drift_bps"] is not None
               for row in result.snapshot["toxicity"])
    # Own fills stay unmeasured and empty: zero fabricated fills or markouts.
    assert result.unmeasured == ("own_fills", "own_markouts")
    assert all(row["fill_count"] == 0 for row in result.snapshot["pnl_attribution"])


def test_public_print_volatility_fits_the_engine_exact_decimal_bound():
    bars, sigma = lpf._public_trade_bars(json.loads(raw(_irrational_tape("BTC", 100_000))), "BTC", FEED_NOW)
    assert bars and sigma > 0
    assert len(sigma.as_tuple().digits) <= 16
    assert mm._decimal(sigma, nonnegative=True) == sigma
    assert abs(sigma * sigma - D(209) / 36) < D("1e-12")


# --- 2. telemetry_spine Binance fallback -------------------------------------------------------------


HL_CTX = [{"universe": [{"name": "BTC"}, {"name": "ETH"}]},
          [{"funding": "0.0001", "markPx": "100"}, {"funding": "0.00002", "markPx": "200"}]]
DEAD_DEX = [{"universe": [{"name": "xyz:X"}]}, [{"openInterest": "0"}]]
BYBIT = {"retCode": 0, "result": {"list": [
    {"symbol": "BTCUSDT", "fundingRate": "0.0008", "fundingIntervalHour": "8", "markPrice": "100.2"},
]}}
OKX = {"code": "0", "data": [
    {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "fundingRate": "0.0004",
     "fundingTime": "1800000000000", "nextFundingTime": "1800014400000"},
    {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "fundingRate": "0.0002",
     "fundingTime": "1800000000000", "nextFundingTime": "1800028800000"},
    {"instId": "BTC-USD-SWAP", "instType": "SWAP", "fundingRate": "9",
     "fundingTime": "1800000000000", "nextFundingTime": "1800028800000"},
]}


def _spine(binance=None, okx=OKX, bybit=BYBIT):
    def post(url, *, json, timeout):
        return HL_CTX if json.get("dex") is None else DEAD_DEX

    def get(url, *, params, timeout):
        if url.startswith(spine.BINANCE_FUTURES):
            if isinstance(binance, BaseException):
                raise binance
            return binance
        replies = {spine.BINANCE_SPOT_BOOK: {"symbol": "USDCUSDT", "bidPrice": "0.9999", "askPrice": "1.0001"},
                   spine.BYBIT_TICKERS: bybit, spine.OKX_FUNDING: okx}
        reply = replies[url]
        if isinstance(reply, BaseException):
            raise reply
        return copy.deepcopy(reply)

    return spine.build_snapshot(get=get, post=post, now_ms=NOW)


def test_binance_futures_transport_failure_falls_back_to_bybit_and_okx():
    blocked = urllib.error.URLError("certificate verify failed: Hostname mismatch")
    result = _spine(binance=blocked)
    assert result["errors"] == []
    fallback = result["cex_fallback"]
    assert fallback["status"] == "ACTIVE" and fallback["fallback_venues"] == ["bybit", "okx"]
    assert {row["source"] for row in fallback["primary_errors"]} == {"binance", "binance_funding_info"}
    btc, eth = result["funding_spreads"]
    assert D(btc["okx"]["rate_1h"]) == D("0.0001") and D(btc["okx"]["interval_hours"]) == 4
    assert D(eth["okx"]["interval_hours"]) == 8 and "bybit" in btc
    # Fallback prices never enter Binance-labelled fields that arb_router routes as Binance legs.
    assert all("binance" not in row for row in result["funding_spreads"])
    assert result["basis_adjusted_spreads"] == []
    basis, = result["fallback_basis_adjusted_spreads"]
    assert basis["cex_venue"] == "bybit" and D(basis["cex_mark_usdt"]) == D("100.2")
    body = {key: value for key, value in result.items() if key != "snapshot_sha256"}
    assert result["snapshot_sha256"] == refresh._text_sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")))


def test_failed_fallback_keeps_every_error_and_fails_closed():
    result = _spine(binance=TimeoutError("x"), okx=urllib.error.URLError("down"), bybit=OSError("down"))
    assert {row["source"] for row in result["errors"]} == {"binance", "binance_funding_info", "bybit", "okx"}
    assert result["cex_fallback"]["status"] == "FAILED"
    assert result["fallback_basis_adjusted_spreads"] == []


def test_corrupt_binance_payload_is_an_error_not_a_reachability_fallback():
    result = _spine(binance={"not": "a list"})
    assert "cex_fallback" not in result
    assert {row["source"] for row in result["errors"]} >= {"binance", "binance_funding_info"}


def test_okx_interval_must_be_whole_hours():
    bad = copy.deepcopy(OKX)
    bad["data"][0]["nextFundingTime"] = bad["data"][0]["fundingTime"]
    result = _spine(binance=urllib.error.URLError("blocked"), okx=bad)
    assert {"coin": "BTC", "error": "ValueError", "source": "okx_funding"} in result["errors"]


@pytest.mark.parametrize("url", ["https://evil.example.com/v5", "http://api.bybit.com/v5/market/tickers",
                                 "https://user:pw@www.okx.com/api", "https://www.okx.com.evil.io/api"])
def test_telemetry_transport_refuses_non_allowlisted_hosts(url):
    with pytest.raises(ValueError):
        spine._check_public_url(url)
    spine._check_public_url(spine.OKX_FUNDING)
    assert spine.PUBLIC_HOSTS == {"api.hyperliquid.xyz", "fapi.binance.com", "api.binance.com",
                                  "api.bybit.com", "www.okx.com"}


# --- 3. I2 weather unmatched markets -----------------------------------------------------------------


WX_TS = rec.SAMPLE_RECEIPT_TS_MS


def _wx_transport(extra_kalshi_dates=(), ensemble=None):
    base = rec.build_sample_transport(WX_TS)

    def transport(url, params=None, timeout_s=rec.DEFAULT_TIMEOUT_S):
        if url == rec.OPEN_METEO_ENSEMBLE_URL and ensemble is not None:
            return copy.deepcopy(ensemble)
        doc = copy.deepcopy(base(url, params, timeout_s))
        if url == rec.KALSHI_MARKETS_URL:
            template = doc["markets"][0]
            for day in extra_kalshi_dates:
                market = copy.deepcopy(template)
                market["event_ticker"] = f"KXHIGHCHI-{day.replace('-', '')}"
                market["target_date_utc"] = day
                doc["markets"].append(market)
        return doc

    return transport


def _wx(**kwargs):
    return rec.record_weather_markets(transport=_wx_transport(**kwargs), clock=lambda: WX_TS,
                                      out_dir=None, data_dir=None, dry_run=True)


def test_unmatched_weather_market_is_skipped_not_fatal():
    res = _wx(extra_kalshi_dates=("2026-11-28",))
    assert res["status"] == "OK" and res["valid"] is True
    assert res["skipped_unmatched_cities"] == ["Chicago"]
    assert res["skipped_counts"]["weather_unmatched_markets"] == 1
    skipped, = res["skipped_unmatched_markets"]
    assert skipped["target_date_utc"] == "2026-11-28" and skipped["reason"] == "NO_MATCHING_ENSEMBLE_RUN"
    assert not any(row["code"] == "MISSING_MATCHING_ENSEMBLE" for row in res["errors"])
    assert res["snapshot"]["market_count"] == 2


def _other_day_ensemble():
    daily = {"time": ["2026-12-05"]}
    for i in range(1, 32):
        daily[f"temperature_2m_max_gfs_seamless_member{i:02d}"] = [D(str(68 + i % 7))]
    for i in range(1, 52):
        daily[f"temperature_2m_max_ecmwf_ifs025_member{i:02d}"] = [D(str(69 + i % 6))]
    return {"latitude": "40.78", "longitude": "-73.96", "forecast_run_utc": "2026-11-29T06:00:00Z",
            "forecast_available_ts_ms": WX_TS - 3_600_000, "daily": daily}


def test_zero_matched_weather_markets_still_fail_closed():
    res = _wx(ensemble=_other_day_ensemble())
    assert res["status"] == "DEGRADED" and res["snapshot"] is None
    assert any(row["code"] == "MISSING_MATCHING_ENSEMBLE" for row in res["errors"])


def test_non_finite_ensemble_still_fails_closed_with_unmatched_skip():
    res = rec.record_weather_markets(
        transport=lambda url, params=None, timeout_s=8.0: (
            '{"models":[{"member_values":[NaN]}]}' if url == rec.OPEN_METEO_ENSEMBLE_URL
            else _wx_transport(("2026-11-28",))(url, params, timeout_s)),
        clock=lambda: WX_TS, out_dir=None, data_dir=None, dry_run=True)
    assert res["status"] == "DEGRADED" and res["snapshot"] is None


# --- 4. intel roll-up: fixtures never move a live-public DEFCON ----------------------------------------


@pytest.fixture(scope="module")
def sample():
    return refresh.offline_snapshots(NOW)


def _calm_core(docs):
    """Replace the three core producers with calm, re-signed 'live' docs (drops their fixture mark)."""
    ops = copy.deepcopy(docs["ops_sentinel"])
    ops.update(status="OK", errors=[], alerts=[], alert_count=0)
    telemetry = copy.deepcopy(docs["telemetry_spine"])
    telemetry.update(errors=[], funding_spreads=[])
    telemetry["hip3_dislocations"]["markets"] = []
    oracle = copy.deepcopy(docs["oev_oracle"])
    oracle["summary"].update(status="OK", max_dispersion_bp="0")
    oracle["errors"] = []
    for name, doc in (("telemetry_spine", telemetry), ("oev_oracle", oracle)):
        resign(name, doc)
    docs["ops_sentinel"], docs["telemetry_spine"], docs["oev_oracle"] = ops, telemetry, oracle
    return docs


def _counts(summary):
    counts = {}
    for row in summary["upstreams"].values():
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return counts


def test_live_public_quarantines_fixtures_while_sample_drills_keep_full_escalation(sample):
    drill = aggregate_institutional_intel(sample, now_ms=NOW, input_mode="offline-sample")
    assert drill["defcon"] == "DEFCON_1_EMERGENCY"
    assert "COUNTERPARTY_SOLVENCY_EVACUATION" in drill["compound_alerts"]

    live = _calm_core(copy.deepcopy(sample))
    assert live.offline_fixture_feeds == frozenset(sample) - set(LIVE_CORE_FEEDS)
    result = aggregate_institutional_intel(live, now_ms=NOW, input_mode="live-public")
    assert result["defcon"] == "DEFCON_5_CALM" and result["risk_score"] == "0"
    # Only the (live) core oracle doc's informational liquidation-ladder flag remains.
    assert result["compound_alerts"] == [] and set(result["risk_signals"]) <= {"OEV_CLIFF"}
    fixtures = len(sample) - len(LIVE_CORE_FEEDS)
    absent = len(refresh.SNAPSHOT_FILES) - len(sample)  # sql_workbench without duckdb
    assert _counts(result) == {"OK": 3, SIMULATED: fixtures, **({"MISSING": absent} if absent else {})}
    for name in ("counterparty_credit", "venue_sla", "margin_tier", "options_hedger", "portfolio_risk",
                 "regime_detector", "factor_hedge", "compliance_surveillance", "treasury_yield"):
        row = result["upstreams"][name]
        assert row["status"] == SIMULATED and row["simulated_stress_fixture"] is True
        assert row["origin"] == "offline_fixture" and row["integrity"] in {"VERIFIED", "FINGERPRINTED"}
    assert result["upstreams"]["counterparty_credit"]["fixture_status"] == "CRIT"
    provenance = result["live_provenance"]
    assert {"COUNTERPARTY_DEFAULT_WATCH", "MARGIN_ADL_TRIGGERED"} <= set(provenance["simulated_fixture_signals"])
    assert provenance["live_evidence_feed_count"] == 3 and provenance["simulated_feed_count"] == fixtures
    assert result["metrics"]["new_risk_entries_blocked"] is False
    assert "counterparty_evacuation_required" not in result["metrics"]
    assert not any(row["source"] in provenance["simulated_fixture_feeds"] for row in result["opportunities"])
    text = json.dumps(result)
    assert "Sample stressed CEX" not in text and "bravo" not in text and "charlie" not in text
    # Paper display boards still render their desks from the fixture status.
    assert result["zero_capital_warroom"]["active_feeds_count"] == 6
    assert verify_intel_summary(result)


def test_real_live_emergency_still_escalates_in_live_public(sample):
    live = _calm_core(copy.deepcopy(sample))
    doc = copy.deepcopy(live["counterparty_credit"])
    doc["counterparties"][0]["credit_rating"] = "DEFAULT_WATCH"
    resign("counterparty_credit", doc)
    live["counterparty_credit"] = doc  # a producer's real snapshot: no fixture mark
    result = aggregate_institutional_intel(live, now_ms=NOW, input_mode="live-public")
    assert result["upstreams"]["counterparty_credit"]["status"] == "CRIT"
    assert "COUNTERPARTY_SOLVENCY_EVACUATION" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert result["metrics"]["evacuation_review_required"] is True
    assert result["metrics"]["risk_reductions_allowed"] is True


def test_corrupt_or_stale_fixture_still_fails_closed(sample):
    live = _calm_core(copy.deepcopy(sample))
    live["venue_sla"]["summary"]["venue_count"] = 99  # tampered after signing; fixture mark kept
    live["options_hedger"]["now_ms"] = NOW - 86_400_000
    resign("options_hedger", live["options_hedger"])
    result = aggregate_institutional_intel(live, now_ms=NOW, input_mode="live-public")
    assert result["upstreams"]["venue_sla"]["status"] == "INVALID"
    assert result["upstreams"]["venue_sla"]["reason"] == "integrity"
    assert result["upstreams"]["options_hedger"]["reason"] == "stale"


def test_fixture_standing_in_for_a_core_live_feed_is_blind_not_calm(sample):
    result = aggregate_institutional_intel(sample, now_ms=NOW, input_mode="live-public")
    for name in LIVE_CORE_FEEDS:
        assert result["upstreams"][name]["status"] == "INVALID"
        assert result["upstreams"][name]["reason"] == "offline_fixture_in_live_mode"
    assert "COMPOUND_BLIND_TELEMETRY" in result["compound_alerts"]
    assert result["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}
    assert result["metrics"]["new_risk_entries_blocked"] is True


def test_explicit_fixture_names_and_argument_validation(sample):
    docs = dict(_calm_core(copy.deepcopy(sample)))
    plain = aggregate_institutional_intel(docs, now_ms=NOW, input_mode="live-public")
    assert plain["upstreams"]["counterparty_credit"]["status"] == "CRIT"  # no provenance: real evidence
    marked = aggregate_institutional_intel(docs, now_ms=NOW, input_mode="live-public",
                                           offline_fixture_feeds=["counterparty_credit", "not_a_feed"])
    assert marked["upstreams"]["counterparty_credit"]["status"] == SIMULATED
    with pytest.raises(ValueError):
        aggregate_institutional_intel(docs, now_ms=NOW, input_mode="live-public", offline_fixture_feeds="venue_sla")
    with pytest.raises(ValueError):
        aggregate_institutional_intel(docs, now_ms=NOW, input_mode="live-public", offline_fixture_feeds=[1])


def test_snapshot_set_tracks_replacement_and_survives_copies():
    docs = SnapshotSet({"a": 1, "b": 2, "c": 3, "d": 4}, offline_fixture_feeds=("a", "b", "c", "d", "zz"))
    assert docs.offline_fixture_feeds == {"a", "b", "c", "d"}
    docs["a"] = 10
    docs.update(b=20)
    docs.setdefault("c", 30)
    docs |= {"e": 5}
    assert docs.offline_fixture_feeds == {"c", "d"} and docs["c"] == 3
    for clone in (docs.copy(), copy.deepcopy(docs), pickle.loads(pickle.dumps(docs))):
        assert isinstance(clone, SnapshotSet) and clone == docs
        assert clone.offline_fixture_feeds == {"c", "d"}
    del docs["d"]
    assert docs.offline_fixture_feeds == {"c"}


# --- 4b. provenance sidecar and refresh_all_intel modes -----------------------------------------------


def test_provenance_sidecar_binds_fixtures_to_exact_bytes(tmp_path, sample):
    written = refresh.write_snapshots_atomic(tmp_path, sample)
    assert len(written) == len(refresh.SNAPSHOT_FILES)
    assert refresh.PROVENANCE_FILE not in written and (tmp_path / refresh.PROVENANCE_FILE).is_file()
    loaded = refresh.load_snapshots(tmp_path)
    assert loaded.offline_fixture_feeds == frozenset(sample)

    # A producer rewriting a file makes it live evidence again, even with the sidecar unchanged.
    doc = copy.deepcopy(sample["counterparty_credit"])
    doc["alerts"] = []
    resign("counterparty_credit", doc)
    (tmp_path / refresh.SNAPSHOT_FILES["counterparty_credit"]).write_text(json.dumps(doc), encoding="utf-8")
    assert "counterparty_credit" not in refresh.load_snapshots(tmp_path).offline_fixture_feeds

    # A tampered (unsealed) sidecar is ignored entirely, so nothing is quarantined on its word.
    sidecar = tmp_path / refresh.PROVENANCE_FILE
    doc = json.loads(sidecar.read_text(encoding="utf-8"))
    doc["feeds"]["counterparty_credit"]["wire_sha256"] = refresh._text_sha256(json.dumps(doc))
    sidecar.write_text(json.dumps(doc), encoding="utf-8")
    assert refresh.load_snapshots(tmp_path).offline_fixture_feeds == frozenset()


def _live_core_producers(monkeypatch, sample):
    calm = _calm_core(copy.deepcopy(sample))
    monkeypatch.setattr(refresh, "_public_ops", lambda: calm["ops_sentinel"])
    monkeypatch.setattr(refresh, "_public_telemetry", lambda: calm["telemetry_spine"])
    monkeypatch.setattr(refresh, "_public_oracle", lambda: calm["oev_oracle"])


def test_legacy_live_public_flag_quarantines_saved_fixtures(tmp_path, monkeypatch, sample):
    refresh.write_snapshots_atomic(tmp_path, sample)
    _live_core_producers(monkeypatch, sample)
    assert refresh.main(["--state-dir", str(tmp_path), "--now-ms", str(NOW), "--live-public"]) == 0
    summary = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert summary["input_mode"] == "live-public" and summary["defcon"] == "DEFCON_5_CALM"
    assert summary["upstreams"]["counterparty_credit"]["status"] == SIMULATED
    assert verify_intel_summary(summary)
    # The same saved files in saved mode keep the red-team drill.
    assert refresh.main(["--state-dir", str(tmp_path), "--now-ms", str(NOW)]) == 0
    saved = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert saved["defcon"] == "DEFCON_1_EMERGENCY" and "live_provenance" not in saved


@pytest.mark.parametrize("mode", ["sample", "demo"])
def test_mode_sample_and_demo_alias_offline_only(tmp_path, capsys, mode):
    assert refresh.main(["--mode", mode, "--state-dir", str(tmp_path), "--now-ms", str(NOW)]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 5
    summary = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert summary["input_mode"] == "offline-sample" and summary["defcon"] == "DEFCON_1_EMERGENCY"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["intel_summary.json"]


def _offline_network(*_args, **_kwargs):
    raise ConnectionResetError("offline test")


def test_live_public_parity_merges_live_saved_and_fixtures_and_refreshes_golive(tmp_path, monkeypatch, sample):
    _live_core_producers(monkeypatch, sample)
    for name in ("record_usd_rate_map", "record_weather_markets", "record_ground_truth_and_flows"):
        monkeypatch.setattr(rec, name, lambda **_kw: {"valid": False, "errors": [{"code": "OFFLINE_TEST"}]})
    stale_real = copy.deepcopy(sample["funding_basis"])
    stale_real["now_ms"] = NOW - 2 * 3_600_000
    resign("funding_basis", stale_real)
    (tmp_path / refresh.SNAPSHOT_FILES["funding_basis"]).write_text(json.dumps(stale_real), encoding="utf-8")

    merged, now_ms, report = refresh.refresh_live_public_parity(
        tmp_path, now_ms=NOW, transport=_offline_network, clock=lambda: NOW, repo_root=tmp_path)
    assert now_ms == NOW
    assert "funding_basis" not in merged.offline_fixture_feeds  # a saved producer file is real evidence
    summary = aggregate_institutional_intel(merged, now_ms=now_ms, input_mode="live-public")
    assert summary["upstreams"]["funding_basis"]["status"] == "INVALID"  # ...and fails closed when stale
    assert summary["upstreams"]["funding_basis"]["reason"] == "stale"
    assert {summary["upstreams"][name]["status"] for name in LIVE_CORE_FEEDS} == {"OK"}
    assert summary["upstreams"]["mm_quoting"]["status"] == SIMULATED  # live adapter offline -> fixture
    assert report["feeds"]["mm_quoting"]["origin"] == "unavailable"
    assert report["feeds"]["ops_sentinel"]["origin"] == "live_public"
    assert report["feeds"]["usd_rate_map"] == {"origin": "unavailable", "reason": "recorder_degraded",
                                               "codes": ["OFFLINE_TEST"]}
    assert report["venue_rest_probes"]["status"] in {"MEASURED", "UNAVAILABLE"}
    assert report["tuesday_golive"]["status"] == "REFRESHED"
    doc = json.loads((tmp_path / refresh.TUESDAY_GOLIVE_FILE).read_text(encoding="utf-8"))
    assert doc["now_ms"] == NOW and golive.verify_tuesday_golive_snapshot(doc)
    assert doc["live_order_capable"] is False


def test_failed_core_live_refresh_is_invalid_evidence(tmp_path, monkeypatch):
    for name in ("_public_ops", "_public_telemetry", "_public_oracle"):
        monkeypatch.setattr(refresh, name, _offline_network)
    for name in ("record_usd_rate_map", "record_weather_markets", "record_ground_truth_and_flows"):
        monkeypatch.setattr(rec, name, _offline_network)
    merged, now_ms, report = refresh.refresh_live_public_parity(
        tmp_path, now_ms=NOW, transport=_offline_network, clock=lambda: NOW, golive=False)
    summary = aggregate_institutional_intel(merged, now_ms=now_ms, input_mode="live-public")
    assert {summary["upstreams"][name]["status"] for name in LIVE_CORE_FEEDS} == {"INVALID"}
    assert "COMPOUND_BLIND_TELEMETRY" in summary["compound_alerts"]
    assert "tuesday_golive" not in report
    assert all(report["feeds"][name]["reason"] == "ConnectionResetError" for name in LIVE_CORE_FEEDS)


def test_module_flags_stay_paper_only():
    assert spine.PAPER_SHADOW_ONLY is True and spine.LIVE_ORDER_CAPABLE is False
    assert lpf.PAPER_SHADOW_ONLY is True and lpf.LIVE_ORDER_CAPABLE is False
    assert rec.PAPER_SHADOW_ONLY is True and rec.LIVE_ORDER_CAPABLE is False
    source = Path(refresh.__file__).read_text(encoding="utf-8")
    assert "apex.live" not in source.replace("apex.live_public_feeds", "").replace("apex.live_recorders_suite", "")
