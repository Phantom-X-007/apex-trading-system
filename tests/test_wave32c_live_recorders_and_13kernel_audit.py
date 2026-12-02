"""Wave 32-C Regression Suite (Pure Lane A):
Live Public Recorder Real-API Parity (R1 / I2 / G2), 13-Kernel Rust Hot-Path Audit & Handoff Sync.
"""
from __future__ import annotations

import copy
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import live_recorders_suite as rec  # noqa: E402
from apex import weather_markets  # noqa: E402
from apex.app import data as D  # noqa: E402
from apex.rates import usd_rate_map  # noqa: E402
from scripts import refresh_live_master_app as RLM  # noqa: E402

FIXED_TS_MS = rec.SAMPLE_RECEIPT_TS_MS  # 2026-11-29T10:00:00Z


def _fixed_clock(ts: int = FIXED_TS_MS):
    return lambda: ts


def _patched_transport(overrides: Mapping[str, Any], *, base_ts_ms: int = FIXED_TS_MS):
    base = rec.build_sample_transport(base_ts_ms)

    def _transport(url: str, params: Mapping[str, Any] | None = None, timeout_s: float = rec.DEFAULT_TIMEOUT_S) -> Any:
        if url in overrides:
            val = overrides[url]
            if isinstance(val, BaseException):
                raise val
            if callable(val):
                return val(url, params, timeout_s)
            return copy.deepcopy(val)
        return copy.deepcopy(base(url, params, timeout_s))

    return _transport


# ===========================================================================
# 1. R1 Real-API Parity: Deribit SOL_USDC/HYPE_USDC, unquoted legs & Bybit backup
# ===========================================================================


def test_r1_skips_deribit_non_target_linear_usdc_and_unquoted_legs_cleanly(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    deribit = copy.deepcopy(base(rec.DERIBIT_BOOK_SUMMARY_URL, None, 8.0))
    ts = FIXED_TS_MS - 3_000
    deribit["result"].extend([
        {
            "instrument_name": "SOL_USDC-26MAR27-112-P",
            "quote_currency": "USDC",
            "settlement_currency": "USDC",
            "is_linear": True,
            "bid_price": "42.06",
            "ask_price": "43.78",
            "creation_timestamp": ts,
        },
        {
            "instrument_name": "HYPE_USDC-4DEC26-68-C",
            "quote_currency": "USDC",
            "settlement_currency": "USDC",
            "is_linear": True,
            "bid_price": "1.20",
            "ask_price": "1.45",
            "creation_timestamp": ts,
        },
        {
            "instrument_name": "BTC_USDC-25DEC26-250000-C",
            "quote_currency": "USDC",
            "settlement_currency": "USDC",
            "is_linear": True,
            "bid_price": None,
            "ask_price": "50.0",
            "creation_timestamp": ts,
        },
    ])

    # Also mix a dead 0-TVL Aave V3 pool alongside live pools
    defi = copy.deepcopy(base(rec.DEFILLAMA_YIELDS_URL, None, 8.0))
    defi["data"].append({
        "project": "aave-v3",
        "chain": "Scroll",
        "symbol": "USDC",
        "tvlUsd": "0",
        "apyBase": "0",
        "timestamp": FIXED_TS_MS - 10_000,
    })

    res = rec.record_usd_rate_map(
        transport=_patched_transport({
            rec.DERIBIT_BOOK_SUMMARY_URL: deribit,
            rec.DEFILLAMA_YIELDS_URL: defi,
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        out_dir=tmp_path / "out",
        data_dir=tmp_path / "data",
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["skipped_counts"]["deribit_non_target_linear_usdc"] == 2
    assert res["skipped_counts"]["deribit_unquoted_legs"] == 1
    assert usd_rate_map.verify_usd_rate_map_snapshot(res["snapshot"]) is True
    assert res["snapshot"]["summary"]["valid_box_count"] == 2


def test_r1_mixed_inverse_option_is_warning_when_valid_boxes_exist_but_fatal_when_none(tmp_path: Path):
    base = rec.build_sample_transport(FIXED_TS_MS)
    mixed = copy.deepcopy(base(rec.DERIBIT_BOOK_SUMMARY_URL, None, 8.0))
    mixed["result"].append({
        "instrument_name": "BTC-27FEB27-70000-C",
        "quote_currency": "BTC",
        "settlement_currency": "BTC",
        "exercise_style": "EUROPEAN",
        "is_linear": False,
        "bid_price": "0.25",
        "ask_price": "0.26",
        "creation_timestamp": FIXED_TS_MS - 3_000,
    })
    res_ok = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: mixed}),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert res_ok["valid"] is True
    assert res_ok["errors"] == []
    assert any(w["code"] == "NON_LINEAR_OPTION_SKIPPED" for w in res_ok["warnings"])

    only_inv = {"jsonrpc": "2.0", "usOut": (FIXED_TS_MS - 3_000) * 1000, "result": [mixed["result"][-1]]}
    res_bad = rec.record_usd_rate_map(
        transport=_patched_transport({rec.DERIBIT_BOOK_SUMMARY_URL: only_inv}),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert res_bad["valid"] is False
    assert any(e["code"] == "NON_LINEAR_OPTION_SKIPPED" for e in res_bad["errors"])


def test_r1_bybit_fallback_on_binance_network_error_but_not_on_corrupt_data():
    bybit_payload = {
        "retCode": 0,
        "time": FIXED_TS_MS - 2_000,
        "result": {
            "list": [
                {
                    "symbol": "BTCUSDT",
                    "indexPrice": "91500",
                    "markPrice": "91510",
                    "fundingRate": "0.000100",
                    "fundingIntervalHour": "8",
                    "deliveryTime": "0",
                    "openInterestValue": "2500000000",
                },
                {
                    "symbol": "BTCUSDT-26MAR27",
                    "indexPrice": "91500",
                    "markPrice": "93200",
                    "fundingRate": "",
                    "fundingIntervalHour": "",
                    "deliveryTime": str(FIXED_TS_MS + 90 * 86_400_000),
                    "openInterestValue": "12000000",
                },
            ]
        },
    }
    res = rec.record_usd_rate_map(
        transport=_patched_transport({
            rec.BINANCE_PREMIUM_INDEX_URL: rec.RecorderError("NETWORK_ERROR", "SSL mismatch"),
            rec.BYBIT_LINEAR_TICKERS_URL: bybit_payload,
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert res["valid"] is True
    assert "binance_funding_unavailable_bybit_fallback" in res["notes"]
    qids = {q["quote_id"] for q in res["snapshot"]["rate_quotes"]}
    assert "bybit_btcusdt_funding" in qids
    assert "bybit_btcusdt-26mar27_basis" in qids

    # Corrupt Binance data (NaN / bad shape) MUST fail closed and NEVER fall back to Bybit
    res_corrupt = rec.record_usd_rate_map(
        transport=_patched_transport({
            rec.BINANCE_PREMIUM_INDEX_URL: '{"bad": NaN}',
            rec.BYBIT_LINEAR_TICKERS_URL: bybit_payload,
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert res_corrupt["valid"] is False
    assert any(e["code"] == "NON_FINITE_JSON" for e in res_corrupt["errors"])


# ===========================================================================
# 2. I2 Real-API Parity: Mixed Polymarket/Kalshi Filter + Live Open-Meteo Schema
# ===========================================================================


def _build_live_open_meteo_payload(base_temp: int = 58) -> dict[str, Any]:
    daily: dict[str, Any] = {"time": ["2026-11-29", "2026-11-30"]}
    daily["temperature_2m_max_ncep_gefs_seamless"] = [str(base_temp), str(base_temp + 1)]
    for i in range(1, 31):
        daily[f"temperature_2m_max_member{i:02d}_ncep_gefs_seamless"] = [
            str(base_temp - 2 + (i % 6)),
            str(base_temp - 1 + (i % 6)),
        ]
    daily["temperature_2m_max_ecmwf_ifs025_ensemble"] = [str(base_temp), str(base_temp + 2)]
    for i in range(1, 51):
        daily[f"temperature_2m_max_member{i:02d}_ecmwf_ifs025_ensemble"] = [
            str(base_temp - 1 + (i % 5)),
            str(base_temp + (i % 5)),
        ]
    return {
        "latitude": "40.75",
        "longitude": "-74.0",
        "timezone": "GMT",
        "daily": daily,
    }


def test_i2_live_polymarket_kalshi_mixed_filter_and_open_meteo_member_schema():
    # Polymarket /markets returns unrelated non-weather markets -> filtered cleanly, fallback to /events?slug=...
    pm_non_weather = [
        {"id": "559651", "question": "Xi Jinping out before 2027?", "active": True, "closed": False},
        {"id": "559652", "question": "Fed cuts rates in December?", "active": True, "closed": False},
    ]
    pm_nyc_event = [
        {
            "slug": "highest-temperature-in-nyc-on-november-30-2026",
            "title": "Highest temperature in NYC on November 30?",
            "endDate": "2026-11-30T12:00:00Z",
            "closed": False,
            "markets": [
                {
                    "id": "7414481",
                    "groupItemTitle": "55°F or below",
                    "bestAsk": "0.10",
                    "bestBid": "0.08",
                    "outcomePrices": '["0.09", "0.91"]',
                    "liquidityNum": "1200",
                    "updatedAt": "2026-11-29T09:55:00Z",
                    "endDate": "2026-11-30T12:00:00Z",
                },
                {
                    "id": "7414482",
                    "groupItemTitle": "56-59°F",
                    "bestAsk": "0.45",
                    "bestBid": "0.42",
                    "outcomePrices": '["0.435", "0.565"]',
                    "liquidityNum": "5500",
                    "updatedAt": "2026-11-29T09:55:00Z",
                    "endDate": "2026-11-30T12:00:00Z",
                },
                {
                    "id": "7414483",
                    "groupItemTitle": "60°F or higher",
                    "bestAsk": "0.48",
                    "bestBid": "0.44",
                    "outcomePrices": '["0.46", "0.54"]',
                    "liquidityNum": "3200",
                    "updatedAt": "2026-11-29T09:55:00Z",
                    "endDate": "2026-11-30T12:00:00Z",
                },
            ],
        }
    ]
    # Kalshi returns mixed non-weather KXMVECROSSCATEGORY alongside live flat KXHIGHNY rows (including empty 1.0000 no_ask)
    kalshi_mixed = {
        "markets": [
            {
                "ticker": "KXMVECROSSCATEGORY-S2026YQAQ27KUPJOYDZTD",
                "event_ticker": "KXMVECROSSCATEGORY-S2026",
                "status": "active",
            },
            {
                "ticker": "KXHIGHNY-26NOV30-T57",
                "event_ticker": "KXHIGHNY-26NOV30",
                "strike_type": "less",
                "floor_strike": None,
                "cap_strike": 57,
                "yes_ask_dollars": "0.1200",
                "no_ask_dollars": "0.9000",
                "yes_ask_size_fp": "150.00",
                "no_ask_size_fp": "150.00",
                "close_time": "2026-12-01T06:00:00Z",
                "updated_time": "2026-11-29T05:00:00Z",
            },
            {
                "ticker": "KXHIGHNY-26NOV30-B57.5",
                "event_ticker": "KXHIGHNY-26NOV30",
                "strike_type": "between",
                "floor_strike": 57,
                "cap_strike": 58,
                "yes_ask_dollars": "0.3500",
                "no_ask_dollars": "0.6700",
                "yes_ask_size_fp": "200.00",
                "no_ask_size_fp": "200.00",
                "close_time": "2026-12-01T06:00:00Z",
                "updated_time": "2026-11-29T05:00:00Z",
            },
            {
                "ticker": "KXHIGHNY-26NOV30-B59.5",
                "event_ticker": "KXHIGHNY-26NOV30",
                "strike_type": "between",
                "floor_strike": 59,
                "cap_strike": 60,
                "yes_ask_dollars": "0.4000",
                "no_ask_dollars": "0.6200",
                "yes_ask_size_fp": "220.00",
                "no_ask_size_fp": "220.00",
                "close_time": "2026-12-01T06:00:00Z",
                "updated_time": "2026-11-29T05:00:00Z",
            },
            {
                "ticker": "KXHIGHNY-26NOV30-T60",
                "event_ticker": "KXHIGHNY-26NOV30",
                "strike_type": "greater",
                "floor_strike": 60,
                "cap_strike": None,
                "yes_ask_dollars": "0.1500",
                "no_ask_dollars": "1.0000",
                "yes_ask_size_fp": "500.00",
                "no_ask_size_fp": "500.00",
                "close_time": "2026-12-01T06:00:00Z",
                "updated_time": "2026-11-29T05:00:00Z",
            },
        ]
    }

    def _pm_events_handler(_url: str, params: Mapping[str, Any] | None, _timeout: float) -> Any:
        slug = (params or {}).get("slug", "")
        if slug == "highest-temperature-in-nyc-on-november-30-2026":
            return pm_nyc_event
        return []

    res = rec.record_weather_markets(
        transport=_patched_transport({
            rec.POLYMARKET_GAMMA_MARKETS_URL: pm_non_weather,
            rec.POLYMARKET_GAMMA_EVENTS_URL: _pm_events_handler,
            rec.KALSHI_MARKETS_URL: kalshi_mixed,
            rec.OPEN_METEO_ENSEMBLE_URL: _build_live_open_meteo_payload(58),
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        stations=[rec.DEFAULT_WEATHER_STATIONS[0]],
        dry_run=True,
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["skipped_counts"]["polymarket_non_weather"] == 2
    assert res["skipped_counts"]["kalshi_non_weather"] == 1
    assert "polymarket_weather_via_daily_events_slug" in res["notes"]
    assert "open_meteo_synoptic_cycle_inferred" in res["notes"]
    assert res["source_clocks_by_feed"]["open_meteo_ensemble_knyc"]["clock_domain"] == "synoptic_inferred_untimestamped"
    assert res["source_clocks_by_feed"]["open_meteo_ensemble_knyc"]["source_clock_ms"] is None

    snap = res["snapshot"]
    assert weather_markets.verify_weather_snapshot(snap) is True
    assert snap["market_count"] == 2
    assert {m["venue"] for m in snap["markets"]} == {"polymarket", "kalshi"}
    for m in snap["markets"]:
        models = {x["model_name"]: x["member_count"] for x in m["ensemble"]["models"]}
        assert models == {"ECMWF_ENS": 51, "NOAA_GFS": 31}
        total_p = sum((Decimal(v) for v in m["ensemble"]["bucket_probabilities"].values()), Decimal("0"))
        assert total_p == Decimal("1")


# ===========================================================================
# 3. G2 Real-API Parity: DeFiLlama Null-FDV, HTTP 402 Emissions & Binance BCCUSDT
# ===========================================================================


def test_g2_skips_null_fdv_protocols_delisted_zero_binance_pairs_and_http_402_emissions():
    base = rec.build_sample_transport(FIXED_TS_MS)
    fees = copy.deepcopy(base(rec.DEFILLAMA_FEES_OVERVIEW_URL, None, 8.0))
    fees["protocols"].insert(0, {
        "name": "Curve DEX",
        "slug": "curve-dex",
        "symbol": "CRV",
        "total7d": "962968",
        "total30d": "4169903",
        "tvl_usd": "1800000000",
        "fdv_usd": None,
        "event_ts_ms": FIXED_TS_MS - 1_800_000,
    })
    fees["protocols"].insert(1, {
        "name": "Hegic",
        "slug": "hegic",
        "symbol": "HEGIC",
        "total7d": "-674",
        "total30d": "16447.68",
        "tvl_usd": "5655369",
        "fdv_usd": "11024266",
        "event_ts_ms": FIXED_TS_MS - 1_800_000,
    })

    bn_spot = copy.deepcopy(base(rec.BINANCE_SPOT_TICKER_URL, None, 8.0))
    bn_spot.insert(0, {"symbol": "BCCUSDT", "price": "0.00000000"})
    bn_spot.insert(1, {"symbol": "VENUSDT", "price": "0.00000000"})

    res = rec.record_ground_truth_and_flows(
        transport=_patched_transport({
            rec.DEFILLAMA_FEES_OVERVIEW_URL: fees,
            rec.DEFILLAMA_EMISSIONS_URL: rec.RecorderError("HTTP_402", "Upstream returned HTTP 402"),
            rec.BINANCE_SPOT_TICKER_URL: bn_spot,
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert res["status"] == "OK"
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["emissions_source_status"] == "UNAVAILABLE_HTTP_402"
    assert res["snapshot"]["summary"]["emissions_source_status"] == "UNAVAILABLE_HTTP_402"
    assert "defillama_emissions_unavailable_http_402" in res["notes"]
    assert res["skipped_counts"]["defillama_incomplete_protocols"] == 2
    assert res["snapshot"]["summary"]["protocol_count"] == 2
    assert res["snapshot"]["summary"]["h13_korea_premium_count"] == 2
    assert rec.verify_ground_truth_flows_snapshot(res["snapshot"]) is True


def test_g2_still_fails_closed_on_bad_fdv_type_zero_target_binance_price_and_non_402_emissions():
    base = rec.build_sample_transport(FIXED_TS_MS)

    # 1. Explicit bad type for fdv_usd MUST still fail closed
    bad_fees = copy.deepcopy(base(rec.DEFILLAMA_FEES_OVERVIEW_URL, None, 8.0))
    bad_fees["protocols"][0]["fdv_usd"] = "not-a-number"
    r1 = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.DEFILLAMA_FEES_OVERVIEW_URL: bad_fees}),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert r1["valid"] is False
    assert any(e["code"] == "MALFORMED_NUMBER" for e in r1["errors"])

    # 2. Zero price on an actual matched Upbit target coin (BTCUSDT) MUST still fail closed
    bad_bn = copy.deepcopy(base(rec.BINANCE_SPOT_TICKER_URL, None, 8.0))
    bad_bn[0]["price"] = "0.00000000"
    r2 = rec.record_ground_truth_and_flows(
        transport=_patched_transport({rec.BINANCE_SPOT_TICKER_URL: bad_bn}),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert r2["valid"] is False
    assert any(e["code"] == "NON_POSITIVE_NUMBER" for e in r2["errors"])

    # 3. Non-402 error on emissions (e.g. HTTP 500) MUST still fail closed
    r3 = rec.record_ground_truth_and_flows(
        transport=_patched_transport({
            rec.DEFILLAMA_EMISSIONS_URL: rec.RecorderError("HTTP_500", "Upstream returned HTTP 500"),
        }),
        clock=_fixed_clock(FIXED_TS_MS),
        dry_run=True,
    )
    assert r3["valid"] is False
    assert r3["emissions_source_status"] == "ERROR_HTTP_500"
    assert any(e["code"] == "HTTP_500" for e in r3["errors"])


# ===========================================================================
# 4. 13-Kernel Rust Hot-Path Audit in refresh_live_master_app & apex.app.data
# ===========================================================================


EXPECTED_13_KERNELS = {
    "meme_shield",
    "jito_ev",
    "hl_alo",
    "solana_clmm_quote",
    "solana_dlmm_quote",
    "solana_cpmm_quote",
    "solana_cycle_prescreen",
    "solana_cycle_borrow",
    "mc_evm_v3_v4",
    "mc_curve_stableswap",
    "mc_woofi_pmm",
    "mc_sui_deepbook_clob",
    "mc_cycle_borrow",
}


def test_build_fleet_live_audit_and_data_loader_track_all_13_rust_kernels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mock_hot_path = {
        "rust_built": True,
        "rust_enabled": True,
        "rust_version": "0.1.0",
        "kernels": {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "python"},
        "reasons": {"meme_shield": "rust", "jito_ev": "rust", "hl_alo": "python: test"},
        "solana_amm": {
            "kernels": {
                "clmm_quote": "rust",
                "dlmm_quote": "rust",
                "cpmm_quote": "rust",
                "cycle_prescreen": "python",
                "cycle_borrow": "rust",
            },
            "reasons": {
                "clmm_quote": "rust",
                "dlmm_quote": "rust",
                "cpmm_quote": "rust",
                "cycle_prescreen": "python: test",
                "cycle_borrow": "rust",
            },
        },
        "multichain_amm": {
            "kernels": {
                "evm_v3_v4": "rust",
                "curve_stableswap": "rust",
                "woofi_pmm": "rust",
                "sui_deepbook_clob": "python",
                "cycle_borrow": "rust",
            },
            "reasons": {
                "evm_v3_v4": "rust",
                "curve_stableswap": "rust",
                "woofi_pmm": "rust",
                "sui_deepbook_clob": "python: test",
                "cycle_borrow": "rust",
            },
        },
    }
    monkeypatch.setattr(RLM.core_bridge, "hot_path_status", lambda: mock_hot_path)

    audit = RLM.build_fleet_live_audit(repo_root=ROOT, now_ms=FIXED_TS_MS)
    rhp = audit["rust_hot_path"]
    assert set(rhp["kernels"].keys()) == EXPECTED_13_KERNELS
    assert set(rhp["all_kernels"].keys()) == EXPECTED_13_KERNELS
    assert set(rhp["reasons"].keys()) == EXPECTED_13_KERNELS
    assert rhp["total_kernels_count"] == 13
    assert rhp["active_rust_kernels_count"] == 10  # 2 speed_stack + 4 solana_amm + 4 multichain_amm
    assert rhp["speed_stack_active_count"] == 2
    assert rhp["solana_amm_active_count"] == 4
    assert rhp["multichain_amm_active_count"] == 4
    assert set(rhp["kernel_groups"].keys()) == {"speed_stack", "solana_amm", "multichain_amm"}
    assert len(rhp["kernel_groups"]["speed_stack"]) == 3
    assert len(rhp["kernel_groups"]["solana_amm"]) == 5
    assert len(rhp["kernel_groups"]["multichain_amm"]) == 5

    # Persist and verify viewer-safe loader in apex/app/data.py preserves legacy `kernels` (3) + exposes all 13
    fp = tmp_path / "fleet_live_audit.json"
    fp.write_text(json.dumps(audit), encoding="utf-8")
    loaded = D._load_fleet_live_audit(fp)
    assert loaded is not None
    assert loaded["available"] is True
    l_rhp = loaded["rust_hot_path"]
    # Backwards-compat with Wave 27 assertion
    assert set(l_rhp["kernels"].keys()) == {"meme_shield", "jito_ev", "hl_alo"}
    assert set(l_rhp["all_kernels"].keys()) == EXPECTED_13_KERNELS
    assert l_rhp["total_kernels_count"] == 13
    assert l_rhp["active_rust_kernels_count"] == 10
    assert l_rhp["speed_stack_active_count"] == 2
    assert l_rhp["solana_amm_active_count"] == 4
    assert l_rhp["multichain_amm_active_count"] == 4
    assert l_rhp["kernel_groups"]["solana_amm"]["solana_clmm_quote"] == "rust"
    assert l_rhp["kernel_groups"]["multichain_amm"]["mc_curve_stableswap"] == "rust"
    assert l_rhp["kernel_groups"]["multichain_amm"]["mc_sui_deepbook_clob"] == "python"

    # Zero-trust poisoning check on kernel values
    poisoned = copy.deepcopy(audit)
    poisoned["rust_hot_path"]["all_kernels"]["mc_evm_v3_v4"] = "<script>alert(1)</script>"
    poisoned["rust_hot_path"]["all_kernels"]["extra_evil"] = "rust"
    poisoned["rust_hot_path"]["kernels"]["mc_evm_v3_v4"] = "https://evil.example/leak"
    fp.write_text(json.dumps(poisoned), encoding="utf-8")
    loaded_p = D._load_fleet_live_audit(fp)
    assert loaded_p is not None
    assert "extra_evil" not in loaded_p["rust_hot_path"]["all_kernels"]
    assert loaded_p["rust_hot_path"]["all_kernels"]["mc_evm_v3_v4"] == "unknown"
    assert "<script>" not in json.dumps(loaded_p)
    assert "evil.example" not in json.dumps(loaded_p)


def test_agent_handoff_synced_within_125_lines():
    handoff = (ROOT / "docs" / "AGENT_HANDOFF.md").read_text(encoding="utf-8")
    lines = handoff.splitlines()
    assert len(lines) <= 125
    archive_dir = ROOT / "docs" / "archive"
    archive_text = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in sorted(archive_dir.glob("*.md"))
        if p.is_file()
    ) if archive_dir.is_dir() else ""
    combined = handoff + "\n" + archive_text
    assert "#343" in combined
    assert "#344" in combined
    assert "W32-C" in combined
    assert "remain dedicated Lane B" not in handoff
    assert "dedicated Lane B review for W28-E" not in handoff
