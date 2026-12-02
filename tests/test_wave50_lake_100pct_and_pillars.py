"""Comprehensive verification suite for Wave 50-5 (Pure Lane A):
  - `apex/fund/public_pillar_recorders.py`
  - `apex/fund/lake_full_utilization_suite.py`

Covers:
  1. Constitutional safety flags, AST lane purity, zero network when `allow_network=False`,
     and EVGA `_scan_dataset_consumers` detection of ALL 13 under-used data-lake domains.
  2. Causal lookahead-shuffling `prefix_sha256` invariance proof + leaky negative control for
     EVERY signal family (P02 x4, P04, P05, P06, P07, P10, P11, P14, P15).
  3. Zero-key public recorders (offline fallback, mocked live parsing, error degradation,
     SSRF/allowlist/timeout/NaN fail-closed enforcement, exact Decimal Brier & 5-bin ECE,
     3-rung depeg ladder + crisis veto + P15 compliance boundary).
  4. Full 13-domain on-disk fixture integration (including P02 archive cross-check, P14
     HL-tradable-only 1.5 bp ALO filtering, locked holdout poison invariance, zero RuntimeWarnings,
     Inf fail-closed, P11/P15 state persistence).
  5. Canonical dual-seal (`snapshot_sha256 == content_sha256`), zero-float wire discipline,
     viewer safety, and tamper rejection.
"""
from __future__ import annotations

import ast
import copy
import io
import json
import socket
import urllib.request
import warnings
import zipfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from apex.estate_verticals_gap_auditor import _scan_dataset_consumers
from apex.fund import lake_full_utilization_suite as suite
from apex.fund import public_pillar_recorders as rec

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW_MS = rec.DEFAULT_NOW_MS

EXPECTED_13_DOMAINS = (
    "h1_fresh",
    "etf",
    "unlocks",
    "binance_tradfi",
    "binance_bvol",
    "live_paxg",
    "listing_long",
    "futures_delist",
    "depth",
    "m1",
    "universe_ohlcv",
    "llama",
    "notices",
)


# ---------------------------------------------------------------------------
# 1. Constitutional flags, Lane A AST purity & EVGA 13/13 consumer detection
# ---------------------------------------------------------------------------
def test_constitutional_flags_and_ast_lane_purity() -> None:
    for mod in (rec, suite):
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
        assert mod.PROMOTION_CLAIM == "NONE"
    assert rec.READ_ONLY_PUBLIC_DATA is True

    forbidden_mods = {"apex.live", "ccxt", "web3", "eth_account", "solana", "solders", "keyring"}
    for rel in ("apex/fund/public_pillar_recorders.py", "apex/fund/lake_full_utilization_suite.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(alias.name == f or alias.name.startswith(f + ".") for f in forbidden_mods), alias.name
                    if rel.endswith("lake_full_utilization_suite.py"):
                        assert alias.name.split(".")[0] not in {"urllib", "socket", "http", "requests"}
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not any(node.module == f or node.module.startswith(f + ".") for f in forbidden_mods), node.module
                if rel.endswith("lake_full_utilization_suite.py"):
                    assert node.module.split(".")[0] not in {"urllib", "socket", "http", "requests"}


def test_wave50_domain_evidence_map_and_evga_consumer_detection() -> None:
    assert tuple(suite.WAVE50_DOMAIN_EVIDENCE_MAP.keys()) == EXPECTED_13_DOMAINS
    for dkey in EXPECTED_13_DOMAINS:
        entry = suite.WAVE50_DOMAIN_EVIDENCE_MAP[dkey]
        assert entry["dataset_key"] == f"data/{dkey}"
        assert entry["consumer_module"] == "apex/fund/lake_full_utilization_suite.py"
        assert entry["state_path"] == f"state/{entry['evidence_file']}"
        assert entry["evidence_file"].endswith(".json")

    consumers = _scan_dataset_consumers(REPO_ROOT)
    detected = consumers.get("apex/fund/lake_full_utilization_suite.py", frozenset())
    for dkey in EXPECTED_13_DOMAINS:
        assert f"data/{dkey}" in detected, f"EVGA did not detect data/{dkey}"
    assert "data/archive/futures_um" in detected


# ---------------------------------------------------------------------------
# 2. Causal lookahead-shuffling `prefix_sha256` proofs for EVERY signal family
# ---------------------------------------------------------------------------
def test_causal_prefix_sha256_all_nine_signal_families() -> None:
    rng = np.random.default_rng(50_901)

    # P02: all 4 intraday 1h styles
    t_h, n_c = 260, 8
    c_h = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.008, size=(t_h, n_c)), axis=0))
    o_h = np.vstack([c_h[:1], c_h[:-1]])
    hi_h = np.maximum(o_h, c_h) * (1.0 + np.abs(rng.normal(0.004, 0.002, size=(t_h, n_c))))
    lo_h = np.minimum(o_h, c_h) * np.maximum(1.0 - np.abs(rng.normal(0.004, 0.002, size=(t_h, n_c))), 0.5)
    q_h = np.exp(rng.normal(17.0, 0.5, size=(t_h, n_c)))
    for style in ("MOM_24H", "MOM_72H", "BRK_48H", "REV_12H_ALO"):
        proof = suite.prove_signal_causality(
            lambda close, high, low, qvol, _s=style: suite.signal_p02_h1_grid(close, high, low, qvol, style=_s),
            {"close": c_h, "high": hi_h, "low": lo_h, "qvol": q_h},
            seed=50_010,
        )
        assert proof["passed"] is True, (style, proof)
        assert proof["vacuous"] is False
        assert proof["negative_control_detected"] is True
        assert proof["prefix_sha256"] == proof["shuffled_prefix_sha256"]

    # P04: VRP skew signal
    rv = np.clip(48.0 + np.cumsum(rng.normal(0.0, 1.5, size=180)), 20.0, 110.0)
    iv = np.clip(rv + 7.0 + rng.normal(0.0, 3.0, size=180), 25.0, 130.0)
    p04 = suite.prove_signal_causality(suite.signal_p04_vrp_skew, {"iv_pct": iv, "rv_pct": rv}, seed=50_020)
    assert p04["passed"] is True and p04["negative_control_detected"] is True

    # P05: Unified events signal
    c_e = 10.0 * np.exp(np.cumsum(rng.normal(0.0, 0.03, size=(180, 6)), axis=0))
    u_m = np.zeros((180, 6))
    d_m = np.zeros((180, 6))
    l_m = np.zeros((180, 6))
    for j in range(6):
        u_m[12 + j * 10::40, j] = 1.0
        d_m[20 + j * 11::55, j] = 1.0
        l_m[8 + j * 9::48, j] = 1.0
    p05 = suite.prove_signal_causality(
        suite.signal_p05_unified_events,
        {"close": c_e, "unlock_cliff_mask": u_m, "delist_notice_mask": d_m, "listing_notice_mask": l_m},
        seed=50_030,
    )
    assert p05["passed"] is True and p05["negative_control_detected"] is True

    # P06: Cross-asset TradFi/Gold ETF rotation
    c_etf = 100.0 * np.exp(np.cumsum(0.0005 + rng.normal(0.0, 0.01, size=(200, 6)), axis=0))
    p06 = suite.prove_signal_causality(suite.signal_p06_tradfi_gold_rotation, {"close": c_etf}, seed=50_040)
    assert p06["passed"] is True and p06["negative_control_detected"] is True

    # P07: L2 depth + taker-imbalance cascade
    tbq_h = q_h * np.clip(0.5 + rng.normal(0.0, 0.25, size=(t_h, n_c)), 0.05, 0.95)
    dsk_h = np.clip(rng.normal(0.0, 0.2, size=(t_h, n_c)), -0.9, 0.9)
    p07 = suite.prove_signal_causality(
        suite.signal_p07_l2_cascade,
        {"close": c_h, "qvol": q_h, "taker_buy_qvol": tbq_h, "depth_skew": dsk_h},
        seed=50_050,
    )
    assert p07["passed"] is True and p07["negative_control_detected"] is True

    # P10: DeFi yield router
    sup = 1.5e11 * np.exp(np.cumsum(rng.normal(0.0002, 0.002, size=160)))
    tvl = 4.0e8 * np.exp(np.cumsum(rng.normal(0.0, 0.012, size=(160, 5)), axis=0))
    ny = np.clip(600.0 + np.cumsum(rng.normal(0.0, 15.0, size=(160, 5)), axis=0), 50.0, 1800.0)
    p10 = suite.prove_signal_causality(
        suite.signal_p10_defi_yield_router,
        {"stable_supply": sup, "tvl_matrix": tvl, "net_yield_bps_matrix": ny},
        seed=50_060,
    )
    assert p10["passed"] is True and p10["negative_control_detected"] is True

    # P11: Weather probability edge
    pm = rng.uniform(0.15, 0.90, size=80)
    pk = np.clip(pm + rng.choice([-0.15, 0.15], size=80), 0.05, 0.95)
    p11 = suite.prove_signal_causality(
        suite.signal_p11_weather_edge,
        {"ensemble_exceed_prob": pm, "market_mid_prob": pk},
        seed=50_070,
    )
    assert p11["passed"] is True and p11["negative_control_detected"] is True

    # P14: HL maker-only residual stat-arb
    c_u = 50.0 * np.exp(np.cumsum(rng.normal(0.0, 0.025, size=(160, 10)), axis=0))
    q_u = np.exp(rng.normal(17.0, 0.5, size=(160, 10)))
    p14 = suite.prove_signal_causality(
        suite.signal_p14_hl_maker_residual,
        {"close": c_u, "qvol": q_u},
        seed=50_080,
    )
    assert p14["passed"] is True and p14["negative_control_detected"] is True

    # P15: Depeg ladder & crisis veto
    peg = rng.normal(0.0, 10.0, size=120)
    peg[18:25] = -95.0
    peg[40:46] = -180.0
    peg[55:60] = -600.0
    kim = rng.normal(80.0, 90.0, size=120)
    kim[25:32] = 280.0
    p15 = suite.prove_signal_causality(
        suite.signal_p15_depeg_ladder,
        {"peg_dev_bps": peg, "kimchi_bps": kim},
        seed=50_090,
    )
    assert p15["passed"] is True and p15["negative_control_detected"] is True

    # Deliberate leaky function MUST fail `prove_signal_causality`
    def _leaky_signal(close: np.ndarray) -> np.ndarray:
        return np.roll(close, -1, axis=0) - close

    leaky_proof = suite.prove_signal_causality(_leaky_signal, {"close": c_etf}, seed=50_099)
    assert leaky_proof["passed"] is False
    assert leaky_proof["prefix_sha256"] != leaky_proof["shuffled_prefix_sha256"]


# ---------------------------------------------------------------------------
# 3. Zero-key public recorders: offline isolation, mocked live, SSRF & math
# ---------------------------------------------------------------------------
def test_recorders_offline_never_touch_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Network must never be called when allow_network=False")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(urllib.request, "build_opener", _boom)

    r04 = rec.record_p04_deribit_vol_surface(allow_network=False, now_ms=FIXED_NOW_MS)
    r07 = rec.record_p07_hl_l2_depth(allow_network=False, now_ms=FIXED_NOW_MS)
    r10 = rec.record_p10_defi_net_yields(allow_network=False, now_ms=FIXED_NOW_MS)
    r11 = rec.record_p11_weather_resolution_journal(allow_network=False, now_ms=FIXED_NOW_MS)
    r15 = rec.record_p15_peg_kimchi_episodes(allow_network=False, now_ms=FIXED_NOW_MS)

    for doc in (r04, r07, r10, r11, r15):
        assert rec.verify_recorder_payload(doc) is True
        assert doc["snapshot_sha256"] == doc["content_sha256"]
        assert doc["is_live_data"] is False
        assert doc["data_origin"] == rec.ORIGIN_OFFLINE_FALLBACK
        assert doc["network_attempted"] is False
        assert rec.has_raw_float(doc) is False

    # Verify P15 explicit compliance boundary & crisis veto behavior
    assert r15["onshore_krw_rail_executable"] is False
    assert r15["compliance_boundary"] == rec.P15_COMPLIANCE_BOUNDARY
    assert "advisory" in r15["compliance_note"].lower()
    assert rec.score_depeg_rung(Decimal("-10")) == ("PEGGED_NORMAL", Decimal("0"))
    assert rec.score_depeg_rung(Decimal("-35")) == ("WATCH", Decimal("0"))
    assert rec.score_depeg_rung(Decimal("-90")) == ("LADDER_TRANCHE_1", Decimal("0.25"))
    assert rec.score_depeg_rung(Decimal("-200")) == ("LADDER_TRANCHE_2", Decimal("0.50"))
    assert rec.score_depeg_rung(Decimal("-550")) == ("DEPEG_VETO_HALT", Decimal("0"))


def test_exact_decimal_brier_and_ece_calibration_math() -> None:
    records = [
        {"status": "RESOLVED_YES", "forecast_prob": "0.90", "market_mid_prob": "0.70"},
        {"status": "RESOLVED_NO", "forecast_prob": "0.10", "market_mid_prob": "0.30"},
        {"status": "RESOLVED_YES", "forecast_prob": "0.50", "market_mid_prob": "0.50"},
        {"status": "RESOLVED_NO", "forecast_prob": "0.50", "market_mid_prob": "0.50"},
        {"status": "OPEN", "forecast_prob": "0.80", "market_mid_prob": "0.60"},
    ]
    cal = rec.compute_calibration_metrics_decimal(records)
    assert cal["resolved_count"] == 4
    # model brier: ((0.1^2) + (0.1^2) + (0.5^2) + (0.5^2)) / 4 = 0.52 / 4 = 0.130000
    assert cal["model_brier_score"] == "0.130000"
    # market brier: ((0.3^2) + (0.3^2) + (0.5^2) + (0.5^2)) / 4 = 0.68 / 4 = 0.170000
    assert cal["market_brier_score"] == "0.170000"
    # ECE: bin[0]=[0.1,0]: gap=0.1 (1/4); bin[2]=[0.5,0.5]: gap=0.0 (2/4); bin[4]=[0.9,1]: gap=0.1 (1/4) -> ECE = 0.050000
    assert cal["expected_calibration_error"] == "0.050000"
    assert len(cal["calibration_bins"]) == 5


def test_recorders_mocked_live_transport_and_network_error_fallback() -> None:
    def _mock_live(url: str, method: str, params: Any, json_body: Any, timeout_s: float) -> Any:
        if url == rec.DERIBIT_BOOK_SUMMARY_URL:
            ccy = (params or {}).get("currency", "BTC")
            spot = "95000" if ccy == "BTC" else "3500"
            k_atm = "95000" if ccy == "BTC" else "3500"
            k_put = "85500" if ccy == "BTC" else "3150"
            k_call = "104500" if ccy == "BTC" else "3850"
            return {"result": [
                {"instrument_name": f"{ccy}-25DEC26-{k_atm}-C", "underlying_price": spot, "bid_price": "0.04", "ask_price": "0.042", "mark_iv": "55.0"},
                {"instrument_name": f"{ccy}-25DEC26-{k_put}-P", "underlying_price": spot, "bid_price": "0.014", "ask_price": "0.015", "mark_iv": "61.0"},
                {"instrument_name": f"{ccy}-25DEC26-{k_call}-C", "underlying_price": spot, "bid_price": "0.013", "ask_price": "0.014", "mark_iv": "53.0"},
            ]}
        if url == rec.DERIBIT_VOL_INDEX_URL:
            return {"result": {"data": [[FIXED_NOW_MS - 3600_000, "54.0", "56.0", "53.5", "55.8"]]}}
        if url == rec.HL_INFO_URL and (json_body or {}).get("type") == "l2Book":
            return {
                "coin": json_body["coin"],
                "time": FIXED_NOW_MS - 250,
                "levels": [
                    [{"px": "94990", "sz": "2.5", "n": 4}, {"px": "94800", "sz": "5.0", "n": 8}],
                    [{"px": "95010", "sz": "2.0", "n": 3}, {"px": "95200", "sz": "4.5", "n": 7}],
                ],
            }
        if url == rec.HL_INFO_URL and (json_body or {}).get("type") == "vaultDetails":
            return {"apr": "0.155", "tvl": "410000000", "isClosed": False}
        if url == rec.HL_INFO_URL and (json_body or {}).get("type") == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC"}]}, [{"markPx": "95005", "oraclePx": "95000"}]]
        if url == rec.DEFILLAMA_YIELDS_URL:
            return {"data": [{"project": "aave-v3", "chain": "Ethereum", "symbol": "USDC", "tvlUsd": "2000000000", "apy": "5.80", "pool": "p1"}]}
        if url in (rec.PENDLE_ACTIVE_ETH_URL, rec.PENDLE_ACTIVE_ARB_URL):
            return {"markets": [{"name": "SUSDE", "expiry": "2027-03-25T00:00:00Z", "details": {"liquidity": "90000000", "impliedApy": "0.12"}}]}
        if url == rec.OPEN_METEO_ENSEMBLE_URL:
            return {"daily": {"temperature_2m_max_member01": ["52.1"], "temperature_2m_max_member02": ["53.4"]}}
        if url == rec.POLYMARKET_GAMMA_MARKETS_URL:
            return [{"id": "99001", "outcomePrices": '["0.62", "0.38"]', "closed": False}]
        if url == rec.KALSHI_MARKETS_URL:
            return {"markets": [{"ticker": "KXHIGHNY-26DEC02-T50", "yes_bid": 58, "yes_ask": 62, "result": ""}]}
        if url == rec.DEFILLAMA_STABLECOINS_URL:
            return {"peggedAssets": [
                {"id": "2", "symbol": "USDC", "price": "1.0000"},
                {"id": "1", "symbol": "USDT", "price": "1.0001"},
                {"id": "146", "symbol": "USDe", "price": "0.9910"},
            ]}
        if url == rec.UPBIT_TICKER_URL:
            return [{"market": "KRW-BTC", "trade_price": "135500000"}, {"market": "KRW-USDT", "trade_price": "1400"}]
        if url == rec.COINBASE_BTC_USD_URL:
            return {"data": {"base": "BTC", "currency": "USD", "amount": "95000.00"}}
        raise AssertionError(f"Unexpected URL: {url}")

    r04 = rec.record_p04_deribit_vol_surface(allow_network=True, transport=_mock_live, now_ms=FIXED_NOW_MS)
    r07 = rec.record_p07_hl_l2_depth(coins=("BTC", "ETH"), allow_network=True, transport=_mock_live, now_ms=FIXED_NOW_MS)
    r10 = rec.record_p10_defi_net_yields(allow_network=True, transport=_mock_live, now_ms=FIXED_NOW_MS)
    r11 = rec.record_p11_weather_resolution_journal(allow_network=True, transport=_mock_live, now_ms=FIXED_NOW_MS)
    r15 = rec.record_p15_peg_kimchi_episodes(allow_network=True, transport=_mock_live, now_ms=FIXED_NOW_MS)

    for doc in (r04, r07, r10, r11, r15):
        assert rec.verify_recorder_payload(doc) is True
        assert doc["is_live_data"] is True
        assert doc["data_origin"] == rec.ORIGIN_LIVE_PUBLIC
        assert rec.has_raw_float(doc) is False

    assert r04["surfaces"]["BTC"]["dvol_index_pct"] == "55.80"
    assert r04["surfaces"]["BTC"]["skew_25d_proxy_iv_points"] == "8.00"
    assert r07["books"]["BTC"]["source_clock_ms"] == FIXED_NOW_MS - 250
    assert "USDe" in r15["depeg_assets"]

    # Network failure degrades cleanly to OFFLINE_FALLBACK_AFTER_NETWORK_ERROR and NEVER claims live!
    def _fail_transport(*_a: Any, **_kw: Any) -> Any:
        raise TimeoutError("simulated timeout")

    f04 = rec.record_p04_deribit_vol_surface(allow_network=True, transport=_fail_transport, now_ms=FIXED_NOW_MS)
    assert rec.verify_recorder_payload(f04) is True
    assert f04["is_live_data"] is False
    assert f04["data_origin"] == rec.ORIGIN_OFFLINE_AFTER_ERROR


def test_public_url_ssrf_timeout_and_nan_refusals() -> None:
    bad_urls = (
        "http://www.deribit.com/api/v2/public/get_book_summary_by_currency",
        "https://127.0.0.1/info",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/api",
        "https://user:pass@www.deribit.com/api",
        "https://www.deribit.com:8443/api",
        "",
    )
    for u in bad_urls:
        with pytest.raises(rec.PublicRecorderError):
            rec.validate_public_url(u)

    with pytest.raises(rec.PublicRecorderError):
        rec.validate_public_url(rec.HL_INFO_URL, method="POST", json_body={"type": "order"})
    with pytest.raises(rec.PublicRecorderError):
        rec.validate_public_url(rec.DEFILLAMA_YIELDS_URL, method="POST", json_body={"type": "l2Book"})
    for bad_t in (0.1, 45.0, True, "NaN", "Infinity"):
        with pytest.raises(rec.PublicRecorderError):
            rec.validate_timeout_s(bad_t)
    with pytest.raises(rec.PublicRecorderError):
        rec.decode_json_strict('{"val": NaN}')
    with pytest.raises(rec.PublicRecorderError):
        rec.decode_json_strict('{"val": Infinity}')


# ---------------------------------------------------------------------------
# 4. Offline suite execution, dual-seal, tamper rejection & forbidden paths
# ---------------------------------------------------------------------------
def test_master_suite_offline_determinism_dual_seal_and_tamper_rejection(tmp_path: Path) -> None:
    empty_data = tmp_path / "no_data"
    state_a = tmp_path / "state_a"
    state_b = tmp_path / "state_b"

    res_a = suite.run_lake_full_utilization_suite(
        tmp_path, data_root=empty_data, state_root=state_a, allow_network=False, now_ms=FIXED_NOW_MS,
    )
    res_b = suite.run_lake_full_utilization_suite(
        tmp_path, data_root=empty_data, state_root=state_b, allow_network=False, now_ms=FIXED_NOW_MS,
    )

    assert suite.verify_lake_suite_snapshot(res_a) is True
    assert res_a["snapshot_sha256"] == res_a["content_sha256"]
    assert res_a["snapshot_sha256"] == res_b["snapshot_sha256"]
    assert rec.has_raw_float(res_a) is False
    # Wave 57: empty data_root -> 0 real-origin domains covered (no synthetic inflation)
    assert res_a["domains_covered_count"] == 0
    assert res_a["projected_evga_utilization_pct"] == "0.00"
    assert res_a["causal_proofs_summary"]["all_passed"] is True
    assert res_a["causal_proofs_summary"]["all_negative_controls_detected"] is True

    # Verify all 9 child state files + master file exist and verify independently
    assert (state_a / suite.MASTER_SUITE_FILENAME).is_file()
    for pid, (fname, expected_schema) in suite.WAVE50_PILLAR_BOOK_FILES.items():
        fp = state_a / fname
        assert fp.is_file(), f"Missing {fname}"
        child = json.loads(fp.read_text(encoding="utf-8"))
        assert suite.verify_pillar_book_snapshot(child, expected_schema=expected_schema) is True
        assert child["snapshot_sha256"] == child["content_sha256"]
        assert child["snapshot_sha256"] == res_a["books"][pid]["snapshot_sha256"]

    # Tamper checks (must fail closed)
    t1 = copy.deepcopy(res_a)
    t1["domains_covered_count"] = 12
    assert suite.verify_lake_suite_snapshot(t1) is False

    t2 = copy.deepcopy(res_a)
    t2["snapshot_sha256"] = "0" * 64
    assert suite.verify_lake_suite_snapshot(t2) is False

    t3 = copy.deepcopy(res_a)
    t3["live_order_capable"] = True
    assert suite.verify_lake_suite_snapshot(t3) is False

    t4 = copy.deepcopy(res_a)
    t4["injected_float"] = 1.2345
    assert suite.verify_lake_suite_snapshot(t4) is False

    # Forbidden paths refused fail-closed
    for bad in ("mainnet", "testnet", "m1_oos", "y2026", "y2026_ext"):
        with pytest.raises(suite.LakeSuiteError):
            suite.run_lake_full_utilization_suite(
                tmp_path, data_root=tmp_path / bad, state_root=tmp_path / "st_bad", allow_network=False,
            )
    for bad_state in ("mainnet", "testnet", ".git"):
        with pytest.raises(suite.LakeSuiteError):
            suite.run_lake_full_utilization_suite(
                tmp_path, data_root=empty_data, state_root=tmp_path / bad_state, allow_network=False,
            )


# ---------------------------------------------------------------------------
# 5. Full 13-domain synthetic on-disk lake fixture + holdout poison invariance
# ---------------------------------------------------------------------------
def _build_full_13_domain_fixture(data_root: Path, *, poison_holdout: bool = False) -> None:
    rng = np.random.default_rng(50_777)
    poison_mult = 9.5 if poison_holdout else 1.0

    # 1. data/h1_fresh (6 coins, 2024-11-01..2025-01-10 -> crosses holdout boundary!)
    h1_dir = data_root / "h1_fresh"
    h1_dir.mkdir(parents=True, exist_ok=True)
    h1_idx = pd.date_range("2024-11-01 00:00:00", "2025-01-10 23:00:00", freq="h")
    h1_coins = ("BTC", "ETH", "SOL", "AAVE", "ARB", "LINK")
    h1_frames: dict[str, pd.DataFrame] = {}
    for j, coin in enumerate(h1_coins):
        ret = rng.normal(0.0, 0.004, size=len(h1_idx))
        cl = (100.0 + 25.0 * j) * np.exp(np.cumsum(ret))
        cl = np.where(h1_idx > suite.DEV_END, cl * poison_mult, cl)
        op = np.concatenate([[cl[0]], cl[:-1]])
        hi = np.maximum(op, cl) * 1.003
        lo = np.minimum(op, cl) * 0.997
        df = pd.DataFrame({"open": op, "high": hi, "low": lo, "close": cl, "t": h1_idx})
        df.to_parquet(h1_dir / f"{coin}.parquet", index=False)
        h1_frames[coin] = df

    # 1b. data/archive/futures_um (overlapping BTC & ETH 2024-12 monthly zips for cross-check!)
    for coin in ("BTC", "ETH"):
        zdir = data_root / "archive" / "futures_um" / f"{coin}USDT" / "1h"
        zdir.mkdir(parents=True, exist_ok=True)
        sub = h1_frames[coin].loc[(h1_frames[coin]["t"] >= "2024-12-01") & (h1_frames[coin]["t"] <= suite.DEV_END)].copy()
        csv_df = pd.DataFrame({
            "open_time": (sub["t"].astype("int64") // 10**6),
            "open": sub["open"],
            "high": sub["high"],
            "low": sub["low"],
            "close": sub["close"],
            "volume": 1000.0,
            "close_time": (sub["t"].astype("int64") // 10**6) + 3599_999,
            "quote_volume": 2.5e7,
            "count": 500,
            "taker_buy_volume": 500.0,
            "taker_buy_quote_volume": 1.25e7,
            "ignore": 0,
        })
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{coin}USDT-1h-2024-12.csv", csv_df.to_csv(index=False))
        (zdir / f"{coin}USDT-1h-2024-12.zip").write_bytes(buf.getvalue())

    # 2. data/etf (5 daily ETF CSVs)
    etf_dir = data_root / "etf"
    etf_dir.mkdir(parents=True, exist_ok=True)
    d_idx = pd.date_range("2024-03-01", "2025-02-01", freq="D")
    for j, sym in enumerate(("GLD", "SLV", "SPY", "QQQ", "TLT")):
        cl = (120.0 + 15.0 * j) * np.exp(np.cumsum(0.0003 + rng.normal(0.0, 0.008, size=len(d_idx))))
        cl = np.where(d_idx > suite.DEV_END, cl * poison_mult, cl)
        op = np.concatenate([[cl[0]], cl[:-1]])
        pd.DataFrame({
            "time": d_idx.strftime("%Y-%m-%d"),
            "open": op,
            "high": np.maximum(op, cl) * 1.005,
            "low": np.minimum(op, cl) * 0.995,
            "close": cl,
            "volume": 100000,
        }).to_csv(etf_dir / f"{sym}_D1.csv", index=False)

    # 3. data/binance_tradfi (4 forward TradFi perps)
    tr_dir = data_root / "binance_tradfi"
    tr_dir.mkdir(parents=True, exist_ok=True)
    tr_idx = pd.date_range("2026-01-01", periods=90 * 24, freq="h")
    for j, sym in enumerate(("XAUUSDT", "XAGUSDT", "SPYUSDT", "QQQUSDT")):
        cl = (2600.0 if sym == "XAUUSDT" else 100.0 + 20.0 * j) * np.exp(np.cumsum(rng.normal(0.0, 0.002, size=len(tr_idx))))
        pd.DataFrame({"close": cl, "qvol": 5.0e6}, index=tr_idx).to_parquet(tr_dir / f"{sym}.parquet")

    # 4. data/live_paxg (PAXG 5-minute tape)
    px_dir = data_root / "live_paxg"
    px_dir.mkdir(parents=True, exist_ok=True)
    p5_idx = pd.date_range("2026-11-28", periods=200, freq="5min")
    p5_cl = 2605.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0004, size=len(p5_idx))))
    pd.DataFrame({
        "open": p5_cl, "high": p5_cl * 1.001, "low": p5_cl * 0.999, "close": p5_cl, "volume": 15.0,
    }, index=p5_idx).to_parquet(px_dir / "PAXG_5m.parquet")

    # 5. data/unlocks, data/notices, data/listing_long, data/futures_delist
    u_dir = data_root / "unlocks"
    u_dir.mkdir(parents=True, exist_ok=True)
    u_idx = pd.date_range("2024-01-01", "2025-01-15", freq="D")
    for coin in ("ARB", "OP", "APT", "SUI"):
        sup = np.full(len(u_idx), 1_000_000.0)
        sup[60:] = 1_050_000.0
        sup[180:] = 1_120_000.0
        pd.DataFrame({"unlocked": sup}, index=u_idx).to_parquet(u_dir / f"{coin}.parquet")

    n_dir = data_root / "notices"
    (n_dir / "bodies").mkdir(parents=True, exist_ok=True)
    (n_dir / "bodies" / "sample_notice.json").write_text('{"id":"1"}', encoding="utf-8")
    pd.DataFrame({
        "date": pd.to_datetime(["2024-05-10", "2024-08-20"]),
        "released": pd.to_datetime(["2024-05-10 06:00:00", "2024-08-20 06:00:00"]),
        "kind": ["delist", "delist"],
        "coin": ["ARB", "OP"],
        "title": ["Notice 1", "Notice 2"],
    }).to_parquet(n_dir / "notices.parquet", index=False)
    pd.DataFrame({
        "released": pd.to_datetime(["2024-04-05 08:00:00", "2024-09-12 08:00:00"]),
        "arm": ["perp", "perp"],
        "coin": ["APT", "SUI"],
        "title": ["List APT", "List SUI"],
        "code": ["c1", "c2"],
    }).to_parquet(n_dir / "listings.parquet", index=False)

    ll_dir = data_root / "listing_long" / "h1" / "perp" / "APTUSDT"
    ll_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"open": [10.0, 10.2], "close": [10.2, 10.4]}, index=pd.date_range("2024-04-05", periods=2, freq="h")).to_parquet(ll_dir / "2024-04.parquet")

    fd_dir = data_root / "futures_delist" / "funding" / "OLDCOINUSDT"
    fd_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"t": pd.date_range("2024-05-01", periods=10, freq="8h"), "rate": np.full(10, -0.0002)}).to_parquet(fd_dir / "2024-05.parquet")

    # 6. data/binance_bvol
    bv_dir = data_root / "binance_bvol"
    bv_dir.mkdir(parents=True, exist_ok=True)
    b_idx = pd.date_range("2024-01-01", "2025-01-20", freq="D")
    for coin in ("BTC", "ETH"):
        iv = np.clip(55.0 + np.cumsum(rng.normal(0.0, 1.2, size=len(b_idx))), 25.0, 120.0)
        iv = np.where(b_idx > suite.DEV_END, iv * poison_mult, iv)
        pd.DataFrame({"iv": iv}, index=b_idx).to_parquet(bv_dir / f"{coin}.parquet")

    # 7. data/depth & data/m1
    dep_dir = data_root / "depth"
    dep_dir.mkdir(parents=True, exist_ok=True)
    dep_idx = pd.date_range("2024-01-01", "2025-01-15", freq="5D")
    for coin in ("BTC", "ETH", "SOL"):
        pd.DataFrame({
            "depth1": np.full(len(dep_idx), 1.5e6),
            "depth5": np.full(len(dep_idx), 6.0e6),
            "skew5": rng.normal(0.0, 0.12, size=len(dep_idx)),
        }, index=dep_idx).to_parquet(dep_dir / f"{coin}USDT.parquet")

    m1_dir = data_root / "m1"
    m1_dir.mkdir(parents=True, exist_ok=True)
    m1_idx = pd.date_range("2024-12-20 00:00:00", "2025-01-02 23:59:00", freq="1min")
    for coin in ("BTC", "ETH"):
        cl = 50000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0005, size=len(m1_idx))))
        cl = np.where(m1_idx > suite.DEV_END, cl * poison_mult, cl)
        qv = np.exp(rng.normal(12.0, 0.6, size=len(m1_idx)))
        tbq = qv * np.clip(0.5 + rng.normal(0.0, 0.2, size=len(m1_idx)), 0.1, 0.9)
        pd.DataFrame({"open": cl, "close": cl, "qvol": qv, "tbq": tbq, "0": m1_idx}).to_parquet(m1_dir / f"{coin}.parquet", index=False)

    # 8. data/llama
    ll_root = data_root / "llama"
    (ll_root / "tvl").mkdir(parents=True, exist_ok=True)
    l_idx = pd.date_range("2024-01-01", "2025-01-15", freq="D")
    pd.DataFrame({"supply": 1.6e11 * np.exp(np.cumsum(rng.normal(0.0002, 0.002, size=len(l_idx))))}, index=l_idx).to_parquet(ll_root / "stable.parquet")
    for tok in ("AAVE", "PENDLE", "MKR", "UNI"):
        pd.DataFrame({"tvl": 6.0e8 * np.exp(np.cumsum(rng.normal(0.0001, 0.01, size=len(l_idx))))}, index=l_idx).to_parquet(ll_root / "tvl" / f"{tok}.parquet")

    # 9. data/universe_ohlcv (10 HL-tradable coins + 2 non-HL decoys!)
    uo_dir = data_root / "universe_ohlcv"
    uo_dir.mkdir(parents=True, exist_ok=True)
    u_daily = pd.date_range("2024-01-01", "2025-01-20", freq="D")
    for j, coin in enumerate(("BTC", "ETH", "SOL", "AVAX", "ARB", "OP", "SUI", "APT", "LINK", "AAVE", "NONHLDECOY1", "NONHLDECOY2")):
        cl = (30.0 + 10.0 * j) * np.exp(np.cumsum(rng.normal(0.0, 0.025, size=len(u_daily))))
        cl = np.where(u_daily > suite.DEV_END, cl * poison_mult, cl)
        op = np.concatenate([[cl[0]], cl[:-1]])
        pd.DataFrame({
            "open": op,
            "high": np.maximum(op, cl) * 1.015,
            "low": np.minimum(op, cl) * 0.985,
            "close": cl,
            "volume": 10000,
            "qvol": 2.0e7,
            "trades": 5000,
        }, index=u_daily).to_parquet(uo_dir / f"{coin}USDT.parquet")


def test_full_13_domain_fixture_holdout_invariance_and_zero_warnings(tmp_path: Path) -> None:
    d_clean = tmp_path / "data_clean"
    d_poison = tmp_path / "data_poison"
    st_clean = tmp_path / "state_clean"
    st_poison = tmp_path / "state_poison"
    _build_full_13_domain_fixture(d_clean, poison_holdout=False)
    _build_full_13_domain_fixture(d_poison, poison_holdout=True)

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        res_clean = suite.run_lake_full_utilization_suite(
            tmp_path, data_root=d_clean, state_root=st_clean, allow_network=False, now_ms=FIXED_NOW_MS,
        )
        res_poison = suite.run_lake_full_utilization_suite(
            tmp_path, data_root=d_poison, state_root=st_poison, allow_network=False, now_ms=FIXED_NOW_MS,
        )

    assert suite.verify_lake_suite_snapshot(res_clean) is True
    assert res_clean["domains_with_real_disk_data_count"] == 13
    assert res_clean["domains_covered_count"] == 13
    # Wave 57: fixture builds 13 Wave-50 domains + 1 baseline (archive/futures_um) = 14/20 = 70.00% (never tautological 100%)
    assert res_clean["projected_evga_utilization_pct"] == "70.00"
    assert res_clean["causal_proofs_summary"]["all_passed"] is True

    # Locked holdout poison (> 2024-12-31) MUST leave pre-holdout book hashes bit-identical!
    for pid in ("P02", "P04", "P05", "P06", "P07", "P10", "P14"):
        assert res_clean["books"][pid]["snapshot_sha256"] == res_poison["books"][pid]["snapshot_sha256"], (
            f"Holdout poison altered pre-holdout book {pid}!"
        )

    # Check P02 archive cross-check cleanly matched BTC & ETH overlap
    p02_doc = json.loads((st_clean / "p02_h1_fresh_grid_book.json").read_text(encoding="utf-8"))
    assert p02_doc["archive_crosscheck"]["overlap_coins_count"] == 2
    assert p02_doc["archive_crosscheck"]["overlap_bars_compared"] > 1000
    assert p02_doc["archive_crosscheck"]["reconciliation_status"] == "CLEAN_MATCH"

    # Check P14 filtered out the 2 non-HL decoys & enforced 1.50 bp ALO maker fee
    p14_doc = json.loads((st_clean / "p14_hl_maker_residual_book.json").read_text(encoding="utf-8"))
    assert p14_doc["universe_filter"]["non_hl_filtered_out_count"] == 2
    assert p14_doc["universe_filter"]["hl_tradable_matched_count"] == 10
    assert p14_doc["universe_filter"]["maker_only_alo_fee_bp_per_side"] == "1.50"

    # Check P15 continuous episode archive accumulates across sequential timestamps
    res_next = suite.run_lake_full_utilization_suite(
        tmp_path, data_root=d_clean, state_root=st_clean, allow_network=False, now_ms=FIXED_NOW_MS + 3_600_000,
    )
    assert suite.verify_lake_suite_snapshot(res_next) is True
    p15_doc = json.loads((st_clean / "p15_peg_kimchi_episodes.json").read_text(encoding="utf-8"))
    assert p15_doc["episode_archive_count"] == 2


def test_inf_in_parquet_fails_closed(tmp_path: Path) -> None:
    d_bad = tmp_path / "data_inf"
    bv = d_bad / "binance_bvol"
    bv.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range("2024-01-01", periods=60, freq="D")
    vals = np.full(60, 50.0)
    vals[10] = np.inf
    pd.DataFrame({"iv": vals}, index=idx).to_parquet(bv / "BTC.parquet")

    with pytest.raises(suite.LakeSuiteError):
        suite.build_p04_deribit_vol_surface_book(d_bad, allow_network=False, transport=None, now_ms=FIXED_NOW_MS)
