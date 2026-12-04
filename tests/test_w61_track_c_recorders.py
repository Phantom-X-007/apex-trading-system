"""Wave 61 A8 (Track C): O3 oracle-lag recorder, R1 OKX funding supplement, R2 rate-arb paper book.

All offline: injected transports and clocks only; the network is never touched.
"""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex import live_recorders_suite as lrs
from apex.liq_desk import o3_oracle_lag_analyzer as o3
from apex.liq_desk import o3_oracle_lag_recorder as rec
from apex.rates import r1_supplement_feeds as sup
from apex.rates import r2_paper_book as r2
from apex.rates import usd_rate_map as urm

ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = (
    ROOT / "apex" / "liq_desk" / "o3_oracle_lag_recorder.py",
    ROOT / "apex" / "rates" / "r1_supplement_feeds.py",
    ROOT / "apex" / "rates" / "r2_paper_book.py",
)


# --------------------------------------------------------------------------- shared invariants
@pytest.mark.parametrize("path", NEW_MODULES, ids=lambda p: p.name)
def test_new_modules_are_paper_only_and_import_nothing_live(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = ("apex.live", "apex.desk.execution", "apex.carry_exec", "ccxt", "web3", "eth_account", "solders", "solana")
    assert not [m for m in imported if m.startswith(banned)]
    consts = {n.targets[0].id: n.value.value for n in tree.body
              if isinstance(n, ast.AnnAssign) is False and isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
              and isinstance(n.value, ast.Constant)}
    ann = {n.target.id: n.value.value for n in tree.body
           if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and isinstance(n.value, ast.Constant)}
    consts.update(ann)
    assert consts.get("LIVE_ORDER_CAPABLE") is False
    assert consts.get("PAPER_SHADOW_ONLY") is True
    assert path.read_bytes().count(b"\r\n") == 0


# =========================================================================== O3 oracle-lag recorder
def _paths(tmp_path: Path) -> dict[str, Path]:
    return {"rows_path": tmp_path / "data" / "o3.jsonl", "snapshot_path": tmp_path / "state" / "o3.json",
            "status_path": tmp_path / "state" / "o3_status.json"}


def test_o3_network_is_off_by_default_and_nothing_is_written(tmp_path: Path):
    res = rec.record_oracle_lag(clock=rec._fixture_clock(), **_paths(tmp_path))
    assert res["status"] == "NO_VALID_OBSERVATION"
    assert res["rows"] == [] and res["snapshot"] is None
    assert {e["code"] for e in res["errors"]} == {"NETWORK_DISABLED"}
    assert not (tmp_path / "state" / "o3.json").exists()
    status = json.loads((tmp_path / "state" / "o3_status.json").read_text(encoding="utf-8"))
    assert status["network_enabled"] is False and status["rows_appended"] == 0


def test_o3_fixture_poll_records_sealed_rows_and_snapshot(tmp_path: Path):
    p = _paths(tmp_path)
    res = rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), **p)
    assert res["status"] == "OK" and res["action"] == "written"
    assert len(res["rows"]) == len(rec.DEFAULT_FEEDS)
    lines = p["rows_path"].read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(rec.DEFAULT_FEEDS)
    rows = [json.loads(line) for line in lines]
    assert all(rec.verify_row(r) for r in rows)
    snap = json.loads(p["snapshot_path"].read_text(encoding="utf-8"))
    assert rec.verify_snapshot(snap)
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["latest_poll"]["data_verdict"] == "REAL_DATA_VERIFIED"
    assert o3.verify_o3_oracle_lag_snapshot(snap["latest_poll"])
    # one observation per declared consumer
    assert snap["latest_poll"]["summary"]["total_observations"] == sum(len(f.consumers) for f in rec.DEFAULT_FEEDS)
    hist = snap["history"]
    assert hist["rows_verified"] == len(rec.DEFAULT_FEEDS)
    assert hist["per_feed"]["chainlink_eth_usd_ethereum"]["lag_clock"] == "chain_block"
    assert hist["per_feed"]["pyth_eth_usd"]["cross_clock"] is True
    # a second poll grows the history, never rewrites the log
    rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), **p)
    assert len(p["rows_path"].read_text(encoding="utf-8").splitlines()) == 2 * len(rec.DEFAULT_FEEDS)
    snap2 = json.loads(p["snapshot_path"].read_text(encoding="utf-8"))
    assert snap2["history"]["rows_verified"] == 2 * len(rec.DEFAULT_FEEDS)


def test_o3_failed_poll_preserves_last_valid_snapshot(tmp_path: Path):
    p = _paths(tmp_path)
    rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), **p)
    before = p["snapshot_path"].read_bytes()
    res = rec.record_oracle_lag(clock=rec._fixture_clock(), **p)  # network off
    assert res["action"] == "preserved_last_valid"
    assert p["snapshot_path"].read_bytes() == before


def test_o3_chainlink_lag_is_chain_clock_only_and_pyth_is_flagged_cross_clock(tmp_path: Path):
    """Shifting the PC clock by an hour moves the cross-clock Pyth age but never the Chainlink chain-clock lag."""
    a = rec.record_oracle_lag(transport=rec.build_fixture_transport(chain_lag_s=1_234), clock=rec._fixture_clock(),
                              dry_run=True, **_paths(tmp_path))
    b = rec.record_oracle_lag(transport=rec.build_fixture_transport(chain_lag_s=1_234),
                              clock=rec._fixture_clock(rec.FIXTURE_NOW_MS + 3_600_000), dry_run=True, **_paths(tmp_path))
    rows_a = {r["feed_key"]: r for r in a["rows"]}
    rows_b = {r["feed_key"]: r for r in b["rows"]}
    for key in ("chainlink_eth_usd_ethereum", "chainlink_btc_usd_ethereum"):
        assert rows_a[key]["lag_ms"] == rows_b[key]["lag_ms"] == 1_234_000
        assert rows_a[key]["chain_lag_s"] == 1_234 and rows_a[key]["cross_clock"] is False
    assert rows_b["pyth_eth_usd"]["lag_ms"] - rows_a["pyth_eth_usd"]["lag_ms"] == 3_600_000
    assert rows_a["pyth_eth_usd"]["cross_clock"] is True
    assert not (tmp_path / "state" / "o3.json").exists()  # dry run writes nothing


def test_o3_pyth_publish_time_ahead_of_receipt_is_rejected(tmp_path: Path):
    res = rec.record_oracle_lag(transport=rec.build_fixture_transport(pyth_lag_s=-10), clock=rec._fixture_clock(),
                                dry_run=True, **_paths(tmp_path))
    assert {r["feed_key"] for r in res["rows"]} == {"chainlink_eth_usd_ethereum", "chainlink_btc_usd_ethereum"}
    assert sum(1 for e in res["errors"] if e["code"] == "FUTURE_SOURCE_CLOCK") == 3


def test_o3_no_mid_fill_edge_and_decisions_come_from_the_analyzer(tmp_path: Path):
    res = rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), dry_run=True,
                                **_paths(tmp_path))
    by_id = {s["observation_id"].split(":", 1)[1]: s for s in res["scored"]}
    eth = by_id["chainlink_eth_usd_ethereum:aave_v3"]
    # oracle 3000.00, CEX bid 3020.10: buy the stale protocol, hedge at the bid (never the mid)
    assert eth["side"] == "BUY_PROTOCOL_SELL_CEX"
    assert Decimal(eth["gross_edge_bps"]) == Decimal("67.00")
    assert eth["decision"] == "SHADOW_CAPTURE_ORACLE_LAG" and eth["tos_review_flag"] is True
    assert by_id["pyth_btc_usd:kamino"]["decision"] == "SKIP"
    # a lending market never fills at its oracle: actionable divergence there is not fillable edge
    assert eth["consumer_kind"] == "LENDING" and eth["fill_model_applies"] is False and eth["fillable_actionable"] is False
    avantis = by_id["pyth_eth_usd:avantis"]
    assert avantis["consumer_kind"] == "ORACLE_PRICED_TRADING" and avantis["fillable_actionable"] is True
    hist = rec.summarize_history(res["rows"])
    assert hist["fillable_actionable_observations"] == 1 < hist["actionable_observations"]


def test_o3_cex_fallback_order_coinbase_kraken_binance_usdt_flagged():
    errors: list = []

    def no_coinbase(method, url, payload, timeout_s):
        rec.check_request(method, url, payload)
        if "coinbase" in url:
            raise rec.O3RecorderError("UNREACHABLE", "x")
        if "kraken" in url:
            return {"error": [], "result": {"XXBTZUSD": {"a": ["95011.0", "1", "1"], "b": ["95010.0", "1", "1"]}}}
        return {"symbol": "X", "bidPrice": "3020.00", "askPrice": "3020.50"}

    q = rec.fetch_cex_quotes(["BTC", "ETH"], transport=no_coinbase, clock=rec._fixture_clock(), timeout_s=1.0, errors=errors)
    assert q["BTC"]["venue"] == "kraken" and q["BTC"]["quote_ccy"] == "USD"
    assert q["ETH"]["venue"] == "binance_spot" and q["ETH"]["quote_ccy"] == "USDT"
    assert {e["source"] for e in errors} == {"coinbase_btc", "coinbase_eth"}


@pytest.mark.parametrize("method,url,payload", [
    ("GET", "http://api.exchange.coinbase.com/products/BTC-USD/ticker", None),
    ("GET", "https://evil.example.com/products/BTC-USD/ticker", None),
    ("GET", "https://api.exchange.coinbase.com:8443/products/BTC-USD/ticker", None),
    ("GET", "https://user:pw@api.exchange.coinbase.com/products/BTC-USD/ticker", None),
    ("GET", "https://api.exchange.coinbase.com/orders", None),
    ("GET", "https://api.kraken.com/0/public/Ticker?api_key=x", None),
    ("POST", rec.ETH_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction", "params": ["0x00", "latest"]}),
    ("POST", rec.ETH_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": "0x" + "1" * 40, "data": rec.SEL_LATEST_ROUND_DATA}, "latest"]}),
    ("POST", rec.ETH_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": rec.DEFAULT_FEEDS[0].source_ref, "data": "0xa9059cbb"}, "latest"]}),
    ("POST", rec.ETH_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                               "params": [{"to": rec.DEFAULT_FEEDS[0].source_ref, "data": rec.SEL_DECIMALS,
                                           "from": "0x" + "2" * 40}, "latest"]}),
    ("POST", "https://api.exchange.coinbase.com/products/BTC-USD/ticker", {"a": 1}),
])
def test_o3_request_guard_refuses_non_public_or_writing_calls(method, url, payload):
    with pytest.raises(rec.O3RecorderError) as exc:
        rec.check_request(method, url, payload)
    assert exc.value.code == "REFUSED_REQUEST"


def _round(answer: int, updated: int, round_id: int = 5, answered: int = 5) -> str:
    return "0x" + rec._word(round_id) + rec._word(answer) + rec._word(updated) + rec._word(updated) + rec._word(answered)


@pytest.mark.parametrize("answer,updated,answered,code", [
    (-1, 900, 5, "NON_POSITIVE_ANSWER"),
    (0, 900, 5, "NON_POSITIVE_ANSWER"),
    (300_000_000_000, 1_001, 5, "BAD_UPDATED_AT"),
    (300_000_000_000, 0, 5, "BAD_UPDATED_AT"),
    (300_000_000_000, 900, 4, "STALE_ROUND"),
])
def test_o3_chainlink_round_fails_closed(answer, updated, answered, code):
    block = {"number": hex(1), "timestamp": hex(1_000)}
    with pytest.raises(rec.O3RecorderError) as exc:
        rec.parse_chainlink_round(block, _round(answer, updated, answered=answered), "0x" + rec._word(8))
    assert exc.value.code == code


def test_o3_chainlink_round_decodes_price_and_chain_lag():
    out = rec.parse_chainlink_round({"number": hex(7), "timestamp": hex(1_000)}, _round(301_234_000_000, 940),
                                    "0x" + rec._word(8))
    assert out["oracle_price"] == Decimal("3012.34") and out["chain_lag_s"] == 60 and out["block_number"] == 7
    with pytest.raises(rec.O3RecorderError):
        rec.decode_latest_round_data("0x1234")


def test_o3_tampered_row_is_not_counted_in_history(tmp_path: Path):
    p = _paths(tmp_path)
    rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), **p)
    rows = rec.read_history(p["rows_path"])
    bad = copy.deepcopy(rows[0])
    bad["lag_ms"] = 1
    hist = rec.summarize_history(rows + [bad])
    assert hist["rows_failed_verification"] == 1 and hist["rows_verified"] == len(rows)


def test_o3_each_row_is_scored_alone_so_later_rows_change_nothing_before_them(tmp_path: Path):
    p = _paths(tmp_path)
    rec.record_oracle_lag(transport=rec.build_fixture_transport(), clock=rec._fixture_clock(), **p)
    rec.record_oracle_lag(transport=rec.build_fixture_transport(eth_answer=2_500_00000000),
                          clock=rec._fixture_clock(rec.FIXTURE_NOW_MS + 60_000), **p)
    rows = rec.read_history(p["rows_path"])
    first = rows[: len(rec.DEFAULT_FEEDS)]
    alone, _ = rec.score_rows(first)
    together, _ = rec.score_rows(rows)
    assert together[: len(alone)] == alone


def test_o3_feed_spec_validation():
    with pytest.raises(rec.O3RecorderError):
        rec.OracleFeedSpec("x", "CHAINLINK", "ETH", "not-an-address", "ethereum", Decimal("50"), 3600, ("aave_v3",), 12_000)
    with pytest.raises(rec.O3RecorderError):
        rec.OracleFeedSpec("x", "PYTH", "ETH", "0x" + "a" * 64, "pythnet", Decimal("50"), 60, ("kamino",), 400)
    with pytest.raises(rec.O3RecorderError):
        rec.OracleFeedSpec("x", "PYTH", "ETH", "a" * 64, "pythnet", 0.5, 60, ("kamino",), 400)  # float threshold


# =========================================================================== R1 OKX supplement
FIXED_TS = lrs.SAMPLE_RECEIPT_TS_MS


def _okx_doc(inst: str = "BTC-USDT-SWAP", rate: str = "0.0001", interval_h: int = 8, ts: int | None = FIXED_TS - 1_000):
    funding = FIXED_TS + 3_600_000
    row = {"instType": "SWAP", "instId": inst, "fundingRate": rate, "fundingTime": str(funding),
           "nextFundingTime": str(funding + interval_h * 3_600_000)}
    if ts is not None:
        row["ts"] = str(ts)
    return {"code": "0", "msg": "", "data": [row]}


def test_r1_okx_normalizes_funding_with_interval_from_settlement_times():
    q, meta = sup.normalize_okx_funding(_okx_doc(), inst_id="BTC-USDT-SWAP", receipt_ts_ms=FIXED_TS)
    assert q.venue == "okx" and q.category == "PERP_CARRY" and q.funding_interval_h == 8
    assert q.ts_ms == FIXED_TS - 1_000 and meta["clock_domain"] == "source_event"
    assert meta["liquidity_unmeasured"] is True and meta["exec_cost_assumed"] is True
    assert urm.annualize_funding_apr_pct(q.funding_rate_per_period, 8) == urm.annualize_funding_apr_pct(Decimal("0.0001"), 8)
    q4, _ = sup.normalize_okx_funding(_okx_doc(interval_h=4), inst_id="BTC-USDT-SWAP", receipt_ts_ms=FIXED_TS)
    assert q4.funding_interval_h == 4


def test_r1_okx_untimestamped_reply_is_receipt_only():
    q, meta = sup.normalize_okx_funding(_okx_doc(ts=None), inst_id="BTC-USDT-SWAP", receipt_ts_ms=FIXED_TS)
    assert q.ts_ms == FIXED_TS and meta["source_clock_ms"] is None
    assert meta["clock_domain"] == "receipt_only_untimestamped"


@pytest.mark.parametrize("doc,code", [
    (_okx_doc(interval_h=3), "OKX_UNSUPPORTED_INTERVAL"),
    (_okx_doc(inst="ETH-USDT-SWAP"), "OKX_INSTRUMENT_MISMATCH"),
    ({"code": "51001", "msg": "x", "data": []}, "OKX_BAD_SHAPE"),
    (_okx_doc(ts=FIXED_TS + 5_000), "FUTURE_SOURCE_CLOCK"),
    (_okx_doc(ts=FIXED_TS - 2 * 3_600_000), "STALE_SOURCE_CLOCK"),
    (_okx_doc(rate="NaN"), "NON_FINITE_NUMBER"),
])
def test_r1_okx_fails_closed(doc, code):
    with pytest.raises(lrs.RecorderError) as exc:
        sup.normalize_okx_funding(doc, inst_id="BTC-USDT-SWAP", receipt_ts_ms=FIXED_TS)
    assert exc.value.code == code


def _supp_transport(okx_by_inst: dict):
    base = lrs.build_sample_transport(FIXED_TS)

    def transport(url, params=None, timeout_s=lrs.DEFAULT_TIMEOUT_S):
        if url == sup.OKX_FUNDING_URL:
            val = okx_by_inst[params["instId"]]
            if isinstance(val, BaseException):
                raise val
            return val
        return base(url, params, timeout_s)

    return transport


def test_r1_wrapper_adds_okx_rows_to_the_verified_rate_map(tmp_path: Path):
    okx = {i: _okx_doc(inst=i) for i in sup.DEFAULT_OKX_INSTRUMENTS}
    okx["SOL-USDT-SWAP"] = lrs.RecorderError("HTTP_503", "down")
    res = sup.record_usd_rate_map_with_supplements(transport=_supp_transport(okx), clock=lambda: FIXED_TS,
                                                   out_dir=tmp_path / "state", data_dir=tmp_path / "data")
    assert res["status"] == "OK" and res["supplements"]["okx_funding"]["quotes"] == 2
    assert [e["inst_id"] for e in res["supplements"]["okx_funding"]["errors"]] == ["SOL-USDT-SWAP"]
    snap = json.loads((tmp_path / "state" / "usd_rate_map.json").read_text(encoding="utf-8"))
    assert urm.verify_usd_rate_map_snapshot(snap)
    okx_rows = [r for r in snap["rate_quotes"] if r["venue"] == "okx"]
    assert {r["instrument"] for r in okx_rows} == {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}


def test_r1_wrapper_network_off_by_default_refuses_every_feed(tmp_path: Path):
    res = sup.record_usd_rate_map_with_supplements(clock=lambda: FIXED_TS, out_dir=tmp_path / "state",
                                                   data_dir=tmp_path / "data")
    assert res["supplements"]["network_enabled"] is False
    assert res["status"] != "OK"
    assert not (tmp_path / "state" / "usd_rate_map.json").exists()
    assert {e["code"] for e in res["supplements"]["okx_funding"]["errors"]} == {"NETWORK_DISABLED"}


# =========================================================================== R2 paper book
def test_r2_fixture_report_is_sealed_and_claims_no_verdict():
    rep = r2.run_book(r2.build_fixture_snapshots())
    assert r2.verify_report(rep)
    assert rep["registration_status"] == "PENDING_NOT_IN_HL_EDGE" and rep["verdict"] == "UNREGISTERED_NO_VERDICT"
    assert set(rep["variants"]) == {"base", "double_cost", "lag_1_snapshot", "double_cost_and_lag"}
    assert rep["variants"]["base"]["entries"] >= 1
    assert Decimal(rep["variants"]["double_cost"]["total_pnl_usd"]) < Decimal(rep["variants"]["base"]["total_pnl_usd"])
    ctrl = rep["random_entry_control"]
    assert ctrl["draws"] == 200 and ctrl["held_intervals"] == rep["variants"]["base"]["intervals_held"]
    tampered = dict(rep, verdict="PASS")
    assert not r2.verify_report(tampered)


def test_r2_is_deterministic_and_seeded():
    a = r2.run_book(r2.build_fixture_snapshots())
    b = r2.run_book(r2.build_fixture_snapshots())
    assert a == b
    c = r2.run_book(r2.build_fixture_snapshots(), r2.R2PaperConfig(control_seed=7))
    assert c["variants"] == a["variants"]


def test_r2_future_snapshots_change_nothing_before_them():
    snaps = r2.build_fixture_snapshots(48)
    cfg = r2.R2PaperConfig()
    full, _ = r2.run_variant(snaps, cfg)
    for cut in (10, 25, 40):
        part, _ = r2.run_variant(snaps[:cut], cfg)
        assert full["pnl_curve_tail"][: cut - 1] == part["pnl_curve_tail"]


def test_r2_unobserved_gap_and_missing_leg_accrue_nothing():
    snaps = r2.build_fixture_snapshots(6)
    cfg = r2.R2PaperConfig(switch_cost_bps=Decimal("0"))
    pair = ("aave_usdc", "hl_btc_funding")
    held = [pair] * 5 + [None]
    base = r2._run_path(snaps, held, cfg, 1)
    assert base["intervals_held"] == 5
    gapped = [dict(s) for s in snaps]
    for s in gapped[3:]:
        s["as_of_ms"] = int(s["as_of_ms"]) + 5 * 3_600_000
    out = r2._run_path(gapped, held, cfg, 1)
    assert out["forced_exits"]["gap"] == 1 and out["intervals_held"] == 4
    missing = [dict(s) for s in snaps]
    missing[2]["lend_carry_ladder"] = [r for r in missing[2]["lend_carry_ladder"] if r["quote_id"] != "hl_btc_funding"]
    out2 = r2._run_path(missing, held, cfg, 1)
    assert out2["forced_exits"]["leg_missing"] == 1 and out2["intervals_held"] == 4


def test_r2_accrual_uses_the_interval_start_rates():
    snaps = r2.build_fixture_snapshots(3)
    cfg = r2.R2PaperConfig(switch_cost_bps=Decimal("0"))
    pair = ("aave_usdc", "hl_btc_funding")
    out = r2._run_path(snaps, [pair, pair, None], cfg, 1)
    net0 = r2._interval_net_apr(snaps[0], pair, 1)
    net1 = r2._interval_net_apr(snaps[1], pair, 1)
    expected = (cfg.notional_usd * (net0 + net1) / 100 * 3_600_000 / (365 * 86_400_000)).quantize(Decimal("0.01"))
    assert Decimal(out["total_pnl_usd"]) == expected


def test_r2_rejects_unverified_snapshots_and_filters_manifests():
    snaps = r2.build_fixture_snapshots(3)
    bad = dict(snaps[1])
    bad["as_of_ms"] = int(bad["as_of_ms"]) + 1
    with pytest.raises(r2.R2PaperBookError):
        r2.run_book([snaps[0], bad])

    def manifest(snap, status="OK"):
        return lrs.build_record_manifest(recorder="usd_rate_map", status=status, data_contract=urm.SCHEMA,
                                         recorded_at_ms=int(snap["as_of_ms"]), receipt_ts_ms=int(snap["as_of_ms"]),
                                         source_clock_ms=None, source_clocks_by_feed={}, snapshot=snap, errors=[])

    good = [manifest(s) for s in snaps]
    torn = dict(good[0], status="OK", recorder="x")  # seal no longer matches
    kept, dropped = r2.snapshots_from_manifests(good + [manifest(snaps[0], "DEGRADED"), torn, good[1]])
    assert [s["as_of_ms"] for s in kept] == [s["as_of_ms"] for s in snaps]
    assert dropped == {"bad_manifest_seal": 1, "not_ok": 1, "bad_snapshot": 0, "duplicate_as_of": 1}


def test_r2_config_rejects_floats():
    with pytest.raises(r2.R2PaperBookError):
        r2.R2PaperConfig(notional_usd=1000.0)
