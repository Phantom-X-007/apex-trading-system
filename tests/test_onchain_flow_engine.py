"""Offline tests for the paper-only on-chain flow intelligence engine."""
from __future__ import annotations

import json
import random
import re
from decimal import Decimal as D

import pytest

import apex.onchain_flow_engine as engine
import apex.replay_harness as replay
from apex.onchain_flow_engine import (
    CohortFlow,
    OnchainFlowConfig,
    ProtocolTvlSnapshot,
    StablecoinSnapshot,
    VenueReserveSnapshot,
)

NOW = 1_795_651_200_000
TS = NOW - 30_000
WALLET = "0x" + "beef" + "0" * 32 + "cafe"  # synthetic 40-hex address
RAW_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{40}")


def coin(symbol="USDC", price="1.0000", supply="50000000000", mint="0", pool="40", ts=TS):
    return {"symbol": symbol, "price_usd": price, "total_supply_usd": supply, "net_mint_24h_usd": mint,
            "dex_pool_share_pct": pool, "ts_ms": ts}


def venue(name="binance", total="100000000000", stable="40000000000", f1h="0", f24h="0", delay="0",
          paused=False, ts=TS):
    return {"venue": name, "total_reserves_usd": total, "stablecoin_reserves_usd": stable,
            "net_flow_1h_usd": f1h, "net_flow_24h_usd": f24h, "bridge_queue_delay_s": delay,
            "withdrawals_paused": paused, "ts_ms": ts}


def cohort(cid="mm_cohorts", label="Public MM cohort", asset="HYPE", net="1000000", bal="20000000", ts=TS):
    return {"cohort_id": cid, "label": label, "asset": asset, "net_flow_usd_24h": net, "balance_usd": bal,
            "ts_ms": ts}


def protocol(name="morpho", chain="ethereum", tvl="1000000000", d24="0", d7="0", util="50", ts=TS):
    return {"protocol": name, "chain": chain, "tvl_usd": tvl, "tvl_change_24h_pct": d24, "tvl_change_7d_pct": d7,
            "utilization_pct": util, "ts_ms": ts}


def stable_rows(*records, cfg=None, now=NOW):
    return {r["symbol"]: r for r in engine.evaluate_stablecoins(list(records), now, cfg)["stablecoins"]}


def reasons(result):
    return {(r["key"], r["reason"]) for r in result["rejections"]}


# --- module safety -----------------------------------------------------------------------------


def test_module_is_paper_only_and_never_imports_live_code():
    assert engine.PAPER_SHADOW_ONLY is True
    assert engine.LIVE_ORDER_CAPABLE is False
    assert engine.SCHEMA == "apex.onchain_flow.v1"
    source = open(engine.__file__, encoding="utf-8").read()
    for banned in ("apex.live", "import socket", "urllib", "requests", "httpx", "time.time", "datetime.now"):
        assert banned not in source


# --- component 1: stablecoin peg radar --------------------------------------------------------


def test_svb_style_usdc_depeg_with_curve_pool_imbalance_triggers_crit_haircut():
    rows = stable_rows(coin(price="0.92", mint="-3000000000", pool="90"))
    usdc = rows["USDC"]
    assert usdc["status"] == "CRIT"
    assert D(usdc["peg_dev_bp"]) == D("-800")
    assert usdc["reasons"] == ["DEPEG_CRIT", "POOL_SKEW_CRIT"]
    assert D(usdc["supply_change_24h_pct"]) == D("-6")
    # 800 bp -> 8 % * 2 = 16 %, + 10 % for a >= 85 % pool share.
    assert D(usdc["recommended_haircut_pct"]) == D("26")


def test_peg_thresholds_and_haircut_bands_are_exact():
    rows = stable_rows(
        coin("A", price="0.99760"),                 # -24 bp: OK
        coin("B", price="0.9975"),                  # -25 bp: WARN + haircut floor
        coin("C", price="1.0100"),                  # +100 bp above peg: CRIT
        coin("D", pool="70"),                        # pool WARN, no haircut yet
        coin("E", pool="75"),                        # pool WARN + haircut
        coin("F", pool="85"),                        # pool CRIT
        coin("G", supply="1000000", mint="-100000"),  # -10 % supply: redemption WARN
    )
    assert {k: r["status"] for k, r in rows.items()} == {
        "A": "OK", "B": "WARN", "C": "CRIT", "D": "WARN", "E": "WARN", "F": "CRIT", "G": "WARN"}
    haircut = {k: D(r["recommended_haircut_pct"]) for k, r in rows.items()}
    assert haircut == {"A": 0, "B": D("2"), "C": D("2"), "D": 0, "E": D("5"), "F": D("10"), "G": 0}
    assert rows["G"]["reasons"] == ["MASS_REDEMPTION_WARN"]
    assert rows["C"]["peg_dev_bp"] == "100.0000"


def test_stale_future_and_missing_stablecoin_telemetry_fails_closed():
    cfg = OnchainFlowConfig(required_stablecoins=("USDC", "USDT", "DAI", "USDe"))
    result = engine.evaluate_stablecoins([
        coin("USDC", ts=NOW - 300_001),
        coin("USDT", ts=NOW + 5_001),
        coin("USDe", price="NaN"),
    ], NOW, cfg)
    rows = {r["symbol"]: r for r in result["stablecoins"]}
    assert set(rows) == {"USDC", "USDT", "DAI", "USDe"}
    for row in rows.values():
        assert row["status"] == "CRIT" and row["reasons"] == [engine.STALE_FAIL_CLOSED]
        assert D(row["recommended_haircut_pct"]) == D("100")
    assert {k: r["telemetry"] for k, r in rows.items()} == {
        "USDC": "stale", "USDT": "future", "DAI": "missing", "USDe": "invalid"}
    assert reasons(result) == {("USDC", "stale_telemetry"), ("USDT", "future_timestamp"),
                               ("DAI", "missing_telemetry"), ("USDe", "non_finite_or_malformed_number")}
    # Within the skew / age bounds it is accepted.
    ok = stable_rows(coin("X", ts=NOW + 5_000), coin("Y", ts=NOW - 300_000))
    assert ok["X"]["status"] == ok["Y"]["status"] == "OK"


@pytest.mark.parametrize("field,value,reason", [
    ("price_usd", "Infinity", "non_finite_or_malformed_number"),
    ("price_usd", "-inf", "non_finite_or_malformed_number"),
    ("price_usd", "sNaN", "non_finite_or_malformed_number"),
    ("price_usd", True, "non_finite_or_malformed_number"),
    ("price_usd", 0.9999, "non_finite_or_malformed_number"),
    ("price_usd", "0", "non_positive_value"),
    ("price_usd", "5", "implausible_magnitude"),
    ("total_supply_usd", "-1", "negative_value"),
    ("total_supply_usd", "0", "non_positive_value"),
    ("total_supply_usd", "1e40", "implausible_magnitude"),
    ("net_mint_24h_usd", "60000000001", "inconsistent_net_mint"),
    ("dex_pool_share_pct", "101", "out_of_range"),
    ("dex_pool_share_pct", "-1", "negative_value"),
    ("ts_ms", True, "malformed_timestamp"),
    ("ts_ms", str(TS), "malformed_timestamp"),
    ("ts_ms", 0, "malformed_timestamp"),
])
def test_malformed_stablecoin_fields_reject_and_fail_closed(field, value, reason):
    record = coin(supply="60000000000")
    record[field] = value
    result = engine.evaluate_stablecoins([record], NOW)
    assert [(r["key"], r["field"], r["reason"]) for r in result["rejections"]] == [("USDC", field, reason)]
    assert result["stablecoins"][0]["status"] == "CRIT"
    assert result["stablecoins"][0]["reasons"] == [engine.STALE_FAIL_CLOSED]


def test_duplicate_stablecoin_records_fail_closed_regardless_of_order():
    a, b = coin(price="1.0"), coin(price="0.95")
    for order in ([a, b], [b, a]):
        result = engine.evaluate_stablecoins(order, NOW)
        assert result["stablecoins"][0]["telemetry"] == "duplicate"
        assert result["stablecoins"][0]["status"] == "CRIT"
        assert ("USDC", "duplicate_record") in reasons(result)


def test_dataclass_records_match_mapping_records():
    as_dc = engine.evaluate_stablecoins(
        [StablecoinSnapshot("USDT0", D("0.9970"), D("2000000000"), D("1000000"), D("72"), TS)], NOW)
    as_map = engine.evaluate_stablecoins([coin("USDT0", "0.9970", "2000000000", "1000000", "72")], NOW)
    assert as_dc == as_map
    assert as_dc["stablecoins"][0]["reasons"] == ["DEPEG_WARN", "POOL_SKEW_WARN"]

    dc_snapshot = engine.build_onchain_flow_snapshot(
        [], [VenueReserveSnapshot("okx", D("1000"), D("100"), D("0"), D("-60"), D("0"), False, TS)],
        [CohortFlow("mm_cohorts", "Public MM cohort", "HYPE", D("1000000"), D("20000000"), TS)],
        [ProtocolTvlSnapshot("morpho", "ethereum", D("1000000000"), D("0"), D("0"), D("50"), TS)], NOW)
    map_snapshot = engine.build_onchain_flow_snapshot(
        [], [venue("okx", total="1000", stable="100", f24h="-60")], [cohort()], [protocol()], NOW)
    assert dc_snapshot == map_snapshot
    assert dc_snapshot["venue_reserves"][0]["status"] == "OUTFLOW_WARN"


# --- component 2: venue reserves / bank run ---------------------------------------------------


def test_ftx_style_twenty_percent_outflow_is_bank_run_crit():
    result = engine.evaluate_venue_reserves([venue("ftx_like", total="10000000000", stable="900000000", f24h="-2000000000")], NOW)
    row = result["venue_reserves"][0]
    assert D(row["outflow_24h_pct"]) == D("20")
    assert row["status"] == "BANK_RUN_CRIT"
    assert row["action"] == engine.ACTION_EMERGENCY == "EMERGENCY_REDUCE_ONLY_AND_WITHDRAW"
    assert row["reasons"] == ["OUTFLOW_24H_CRIT"]


def test_paused_withdrawals_and_bridge_queues_drive_actions():
    rows = {r["venue"]: r for r in engine.evaluate_venue_reserves([
        venue("okx", paused=True),
        venue("hyperevm_bridge", delay="1800"),
        venue("arbitrum_bridge", delay="600"),
        venue("bybit", total="1000", stable="100", f24h="-50"),
        venue("intafaced", total="1000", stable="100", f1h="-30", f24h="-30"),
        venue("hyperliquid", total="1000", stable="900", f24h="-49.99", f1h="10", delay="599"),
    ], NOW)["venue_reserves"]}
    status = {k: (r["status"], r["action"]) for k, r in rows.items()}
    assert status == {
        "okx": ("BANK_RUN_CRIT", engine.ACTION_EMERGENCY),
        "hyperevm_bridge": ("BANK_RUN_CRIT", engine.ACTION_EMERGENCY),
        "arbitrum_bridge": ("OUTFLOW_WARN", engine.ACTION_HALT),
        "bybit": ("OUTFLOW_WARN", engine.ACTION_HALT),
        "intafaced": ("OUTFLOW_WARN", engine.ACTION_HALT),
        "hyperliquid": ("NORMAL", engine.ACTION_NORMAL),
    }
    assert engine.ACTION_HALT == "HALT_DEPOSITS_AND_REDUCE_CONCENTRATION"
    assert rows["okx"]["reasons"] == ["WITHDRAWALS_PAUSED"]
    assert rows["intafaced"]["reasons"] == ["OUTFLOW_1H_WARN"]
    assert D(rows["hyperliquid"]["outflow_1h_pct"]) == 0  # inflow never counts as outflow
    assert D(rows["hyperliquid"]["stablecoin_share_pct"]) == D("90")


@pytest.mark.parametrize("field,value,reason", [
    ("total_reserves_usd", "-5", "negative_value"),
    ("total_reserves_usd", "0", "non_positive_value"),
    ("stablecoin_reserves_usd", "200000000000", "inconsistent_stablecoin_reserves"),
    ("net_flow_24h_usd", "nan", "non_finite_or_malformed_number"),
    ("bridge_queue_delay_s", "-1", "negative_value"),
    ("withdrawals_paused", "false", "malformed_boolean"),
    ("withdrawals_paused", 0, "malformed_boolean"),
    ("ts_ms", NOW + 60_000, "future_timestamp"),
    ("ts_ms", NOW - 3_600_001, "stale_telemetry"),
])
def test_bad_venue_telemetry_fails_closed_to_halt_deposits(field, value, reason):
    record = venue()
    record[field] = value
    result = engine.evaluate_venue_reserves([record], NOW)
    assert [(r["key"], r["reason"]) for r in result["rejections"]] == [("binance", reason)]
    row = result["venue_reserves"][0]
    assert (row["status"], row["action"]) == (engine.STALE_FAIL_CLOSED, engine.ACTION_HALT)


def test_required_venue_missing_fails_closed():
    result = engine.evaluate_venue_reserves([venue("binance")], NOW, OnchainFlowConfig(required_venues=("okx",)))
    rows = {r["venue"]: r for r in result["venue_reserves"]}
    assert rows["binance"]["status"] == "NORMAL"
    assert rows["okx"]["status"] == engine.STALE_FAIL_CLOSED and rows["okx"]["telemetry"] == "missing"


# --- component 3: smart money and TVL ---------------------------------------------------------


def test_cohort_aggregation_signals_and_address_masking():
    result = engine.evaluate_smart_money_and_tvl([
        cohort("mm_cohorts", asset="HYPE", net="18000000", bal="420000000"),
        cohort(WALLET, f"Whale {WALLET}", asset="HYPE", net="9000000", bal="150000000"),
        cohort("hlp_vault", asset="BTC", net="-4000000", bal="60000000"),
        cohort("dex_lps", asset="ETH", net="50000", bal="1000000"),   # below min flow: NEUTRAL
        cohort("fresh_fund", asset="SOL", net="2000000", bal="2000000"),  # new position
    ], [], NOW)
    assets = {r["asset"]: r for r in result["smart_money_by_asset"]}
    hype = assets["HYPE"]
    assert hype["signal"] == "ACCUMULATING"
    assert D(hype["net_flow_usd_24h"]) == D("27000000")
    assert D(hype["prior_balance_usd"]) == D("543000000")
    assert D(hype["net_flow_pct"]) == (D("27000000") / D("543000000") * 100).quantize(D("0.0001"))
    assert hype["cohort_count"] == 2 and hype["accumulating_cohorts"] == 2
    assert assets["BTC"]["signal"] == "DISTRIBUTING" and D(assets["BTC"]["net_flow_pct"]) == D("-6.25")
    assert assets["ETH"]["signal"] == "NEUTRAL"
    assert assets["SOL"]["signal"] == "ACCUMULATING" and assets["SOL"]["net_flow_pct"] is None

    text = json.dumps(result)
    assert not RAW_ADDRESS.search(text)
    whale = next(c for c in hype["cohorts"] if c["cohort_id"].startswith("0x"))
    assert whale["cohort_id"] == "0xbeef…cafe"
    assert whale["label"] == "Whale 0xbeef…cafe"
    assert engine.mask_address(f"a {WALLET}, b {WALLET.upper().replace('0X', '0x')}") == \
        "a 0xbeef…cafe, b 0xBEEF…CAFE"


def test_cohort_rejections_duplicates_and_inconsistent_flows():
    result = engine.evaluate_smart_money_and_tvl([
        cohort("a", net="5", bal="1"),                 # inflow larger than ending balance
        cohort("b", bal="-1"),
        cohort("dup"), cohort("dup", net="7"),
        cohort("ok"),
    ], [], NOW)
    assert reasons(result) == {("HYPE", "inconsistent_net_flow"), ("HYPE", "negative_value"),
                               ("dup|HYPE", "duplicate_record")}
    hype = result["smart_money_by_asset"][0]
    assert [c["cohort_id"] for c in hype["cohorts"]] == ["ok"]


def test_utilization_crunch_and_tvl_exodus_alerts():
    result = engine.evaluate_smart_money_and_tvl([], [
        protocol("hyperlend", "hyperevm", util="95"),
        protocol("felix", "hyperevm", d24="-15"),
        protocol("aave", "ethereum", util="80", d7="-30"),
        protocol("morpho", "base", util="89.99", d24="-14.99", d7="-29.99"),
        protocol("hlp", "hyperliquid", util="0"),
    ], NOW)
    rows = {r["protocol"]: r for r in result["protocols"]}
    assert rows["hyperlend"]["flags"] == ["UTILIZATION_CRUNCH"] and rows["hyperlend"]["status"] == "CRIT"
    assert rows["felix"]["flags"] == ["LIQUIDITY_EXODUS"] and rows["felix"]["status"] == "CRIT"
    assert rows["aave"]["flags"] == ["UTILIZATION_HIGH", "TVL_DRAWDOWN_7D"] and rows["aave"]["status"] == "WARN"
    assert rows["morpho"]["flags"] == ["UTILIZATION_HIGH"]
    assert rows["hlp"]["status"] == "OK"

    snapshot = engine.build_onchain_flow_snapshot([], [], [], [
        protocol("hyperlend", "hyperevm", util="95"), protocol("felix", "hyperevm", d24="-20")], NOW)
    summary = snapshot["summary"]
    assert summary["status"] == "CRIT"
    assert summary["utilization_crunch_alerts"] == [
        {"protocol": "hyperlend", "chain": "hyperevm", "utilization_pct": "95.0000"}]
    assert summary["tvl_exodus_alerts"] == [
        {"protocol": "felix", "chain": "hyperevm", "tvl_change_24h_pct": "-20.0000"}]


@pytest.mark.parametrize("field,value,reason", [
    ("utilization_pct", "100.01", "out_of_range"),
    ("utilization_pct", "-0.01", "negative_value"),
    ("tvl_change_24h_pct", "-100.01", "out_of_range"),
    ("tvl_usd", "-1", "negative_value"),
    ("tvl_usd", "Inf", "non_finite_or_malformed_number"),
    ("chain", "bad\nchain", "malformed_identifier"),
])
def test_bad_protocol_telemetry_is_rejected(field, value, reason):
    record = protocol()
    record[field] = value
    result = engine.evaluate_smart_money_and_tvl([], [record], NOW)
    assert result["protocols"] == []
    assert [r["reason"] for r in result["rejections"]] == [reason]


# --- privacy / zero-trust ---------------------------------------------------------------------


@pytest.mark.parametrize("key", [
    "private_key", "api_key", "apiSecret", "mnemonic", "seed_phrase", "password", "customer_orders",
    "customer_id", "client_order_id", "cloid", "email", "kyc_status", "auth_token", "open_orders", "order_id",
])
def test_forbidden_secret_and_customer_keys_reject_records_without_echoing(key):
    leaked = "TOPSECRET-VALUE-123"
    rec_flat = cohort()
    rec_flat[key] = leaked
    rec_nested = coin()
    rec_nested["symbol"] = "USDC"
    rec_nested["meta"] = [{"inner": {key: leaked}}]
    snapshot = engine.build_onchain_flow_snapshot([rec_nested], [], [rec_flat], [], NOW)
    assert {(r["kind"], r["reason"]) for r in snapshot["summary"]["rejections"]} == {
        ("cohort", "forbidden_key"), ("stablecoin", "forbidden_key")}
    assert leaked not in json.dumps(snapshot)
    assert snapshot["stablecoins"][0]["status"] == "CRIT"  # fail closed, never trusted
    assert engine.find_forbidden_keys({"a": [{"b": {key: 1}}]}) == [f"$.a[0].b.{key}"]


def test_secret_like_long_hex_values_are_rejected_and_never_echoed():
    secret = "0x" + "ab" * 32
    result = engine.evaluate_smart_money_and_tvl([cohort(cid=secret)], [], NOW)
    assert [r["reason"] for r in result["rejections"]] == ["secret_like_hex_value"]
    assert secret not in json.dumps(result)


def test_unexpected_and_missing_fields_are_rejected():
    extra = venue()
    extra["notes"] = "x"
    missing = venue("okx")
    del missing["bridge_queue_delay_s"]
    result = engine.evaluate_venue_reserves([extra, missing, "junk"], NOW)
    assert reasons(result) == {("binance", "unexpected_field"), ("okx", "missing_field"), ("#2", "malformed_record")}


def test_full_snapshot_is_viewer_safe():
    sample = engine.offline_sample_inputs()
    sample["reserves"].append(venue(WALLET.lower()))
    snapshot = engine.build_onchain_flow_snapshot(sample["stablecoins"], sample["reserves"], sample["cohorts"],
                                                  sample["protocols"], sample["now_ms"])
    assert engine.viewer_safe_violations(snapshot) == []
    assert not RAW_ADDRESS.search(json.dumps(snapshot))
    assert any(v["venue"] == "0xbeef…cafe" for v in snapshot["venue_reserves"])
    assert engine.viewer_safe_violations({"x": [WALLET]}) == ["$.x[0]"]


# --- component 4: snapshot, determinism, causality, CLI ---------------------------------------


def full_inputs():
    return (
        [coin(price="0.92", pool="90"), coin("USDT"), coin("USDe", price="0.997", pool="72")],
        [venue("ftx_like", total="1000", stable="10", f24h="-200"), venue("hyperliquid")],
        [cohort(), cohort("hlp_vault", asset="BTC", net="-5000000", bal="45000000")],
        [protocol("hyperlend", "hyperevm", util="95")],
    )


def test_snapshot_summary_and_deterministic_sha256():
    stables, reserves, cohorts, protocols = full_inputs()
    snapshot = engine.build_onchain_flow_snapshot(stables, reserves, cohorts, protocols, NOW)
    assert snapshot["schema"] == "apex.onchain_flow.v1"
    assert snapshot["paper_shadow_only"] is True and snapshot["live_order_capable"] is False
    summary = snapshot["summary"]
    assert summary["status"] == "CRIT"
    assert [a["symbol"] for a in summary["depeg_alerts"]] == ["USDC", "USDe"]
    assert [a["venue"] for a in summary["bank_run_alerts"]] == ["ftx_like"]
    assert summary["top_accumulated_asset"] == "HYPE"
    assert summary["top_distributed_asset"] == "BTC"
    assert summary["max_recommended_haircut_pct"] == "26.00"
    assert summary["rejections"] == []
    assert snapshot["snapshot_sha256"] == engine.snapshot_digest(snapshot)
    assert re.fullmatch(r"[0-9a-f]{64}", snapshot["snapshot_sha256"])

    # Input order and Decimal spelling do not change the canonical hash.
    rng = random.Random(5)
    shuffled = [rng.sample(items, len(items)) for items in (stables, reserves, cohorts, protocols)]
    for record in shuffled[0]:
        record["price_usd"] = str(D(record["price_usd"]) * 1) + "000"
    again = engine.build_onchain_flow_snapshot(*shuffled, NOW)
    assert again["snapshot_sha256"] == snapshot["snapshot_sha256"]
    json.loads(engine.canonical_json(snapshot))

    later = engine.build_onchain_flow_snapshot(stables, reserves, cohorts, protocols, NOW + 1)
    assert later["snapshot_sha256"] != snapshot["snapshot_sha256"]


def test_clean_market_is_ok_and_bad_now_ms_raises():
    snapshot = engine.build_onchain_flow_snapshot([coin()], [venue()], [cohort(net="0")], [protocol()], NOW)
    assert snapshot["summary"]["status"] == "OK"
    assert snapshot["summary"]["top_accumulated_asset"] is None
    assert snapshot["summary"]["max_recommended_haircut_pct"] == "0.00"
    for bad in (None, True, 0, -1, 1.5e12, str(NOW)):
        with pytest.raises(ValueError):
            engine.build_onchain_flow_snapshot([], [], [], [], bad)
    with pytest.raises(ValueError):
        engine.build_onchain_flow_snapshot("USDC", [], [], [], NOW)
    with pytest.raises(ValueError):
        OnchainFlowConfig(warn_peg_bp="200")
    with pytest.raises(ValueError):
        OnchainFlowConfig(crit_peg_bp="nan")


def series_frames():
    frames = []
    for step in range(7):
        now = NOW + step * 60_000
        ts = now - 10_000
        frames.append({
            "now_ms": now,
            "stablecoins": [coin(price=str(D("1") - D(step) * D("0.004")), pool=str(60 + step * 4), ts=ts)],
            "reserves": [venue("okx", total="1000000", stable="300000", f24h=str(-step * 30000), ts=ts)],
            "cohorts": [cohort(net=str(step * 500000 - 1000000), ts=ts)],
            "protocols": [protocol(util=str(80 + step * 2), ts=ts)],
        })
    return frames


def test_digest_series_has_zero_lookahead_under_replay_harness():
    frames = series_frames()
    proof = replay.prove_causality(engine.onchain_digest_series, frames, seed=11)
    assert proof["passed"] is True and proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == set(range(1, len(frames)))
    assert proof == replay.prove_causality(engine.onchain_digest_series, frames, seed=11)
    snapshots = engine.evaluate_onchain_series(frames)
    assert snapshots[0]["summary"]["status"] != snapshots[-1]["summary"]["status"]
    assert snapshots[-1]["summary"]["status"] == "CRIT"


def test_replay_harness_catches_a_leaky_detector():
    def leaky(frames):
        digests = engine.onchain_digest_series(frames)
        future_peak = max(len(f.get("stablecoins", [])) + f.get("now_ms", 0) for f in frames)
        return [d ^ future_peak for d in digests]

    proof = replay.prove_causality(leaky, series_frames(), cuts=[3])
    assert proof["passed"] is False and proof["offending_index"] == 0


def test_series_refuses_replayed_reordered_malformed_and_secret_frames():
    frames = series_frames()
    secret_frame = dict(frames[3], api_key="x")
    out = engine.evaluate_onchain_series([frames[1], frames[1], frames[0], frames[2], "junk",
                                          {"now_ms": -5}, secret_frame])
    def frame_reason(s):
        return [r["reason"] for r in s["summary"]["rejections"]]
    assert frame_reason(out[0]) == []
    assert frame_reason(out[1]) == frame_reason(out[2]) == ["non_monotonic_frame"]
    assert frame_reason(out[3]) == []
    assert frame_reason(out[4]) == frame_reason(out[5]) == ["malformed_frame"]
    assert frame_reason(out[6]) == ["forbidden_key"]


def test_offline_sample_cli_writes_atomic_viewer_safe_snapshot(tmp_path, capsys):
    out = tmp_path / "state" / "onchain_flow.json"
    assert engine.main(["--offline-sample", "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written == printed
    assert [p.name for p in out.parent.iterdir()] == ["onchain_flow.json"]  # no temp file left behind
    assert written["schema"] == engine.SCHEMA
    assert written["snapshot_sha256"] == engine.snapshot_digest(written)
    assert written == engine.offline_sample_snapshot()
    assert engine.viewer_safe_violations(written) == []
    assert not RAW_ADDRESS.search(out.read_text(encoding="utf-8"))
    summary = written["summary"]
    assert summary["status"] == "CRIT"
    assert {a["symbol"] for a in summary["depeg_alerts"]} == {"USDe", "FDUSD"}
    assert {a["venue"] for a in summary["bank_run_alerts"]} == {"hyperevm_bridge", "okx"}
    assert summary["utilization_crunch_alerts"][0]["protocol"] == "hyperlend"
    assert summary["top_accumulated_asset"] == "HYPE" and summary["top_distributed_asset"] == "ETH"

    with pytest.raises(SystemExit):
        engine.main([])


def test_atomic_write_keeps_old_file_when_write_fails(tmp_path, monkeypatch):
    target = tmp_path / "onchain_flow.json"
    target.write_text("old", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(engine.os, "replace", boom)
    with pytest.raises(OSError):
        engine.write_atomic(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["onchain_flow.json"]
