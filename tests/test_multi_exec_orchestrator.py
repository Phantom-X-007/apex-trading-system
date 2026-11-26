"""Offline end-to-end tests for the paper multi-execution orchestrator."""
from __future__ import annotations

import ast
import json
import re
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import apex.fund.multi_exec_orchestrator as orch
from apex import telemetry_spine as spine
from apex.arb_router import stamp_snapshot
from apex.fund.portfolio_router import (
    PlaneIsolationConfig,
    SleeveBudget,
    SleeveIntent,
    ThreePlaneIsolationError,
    VenueState,
)

ROOT = Path(__file__).resolve().parents[1]
GEN = 1_795_700_000_000
NOW = GEN + 1_000
APEX_ADDR = "0x" + "1" * 40
BUILDER_ADDR = "0x" + "2" * 40
ISOLATION = PlaneIsolationConfig(APEX_ADDR, intafaced_builder_address=BUILDER_ADDR)
VENUES = ("hyperliquid", "binance")
SLEEVES = ("cross_venue_arb", "hip3_arb", "prop_mm", "hedge_fund_core")
FEES = {"hyperliquid": D("4.5"), "binance": D("5")}
UNMASKED = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


# --- fixtures: a real telemetry_spine snapshot from fake public transports ------------------------


def asset_contexts(rows):
    return [{"universe": [{"name": name} for name in rows]}, list(rows.values())]


def feeds():
    return {
        "hyperliquid": asset_contexts({
            "BTC": {"funding": "0.0045", "markPx": "100"},
            "ETH": {"funding": "0.00001", "markPx": "200"},
        }),
        "xyz": asset_contexts({"xyz:X": {"markPx": "110", "oraclePx": "100", "openInterest": "5000"}}),
        "io": asset_contexts({"io:I": {"openInterest": "0"}}),
        "para": asset_contexts({"para:P": {"openInterest": "0"}}),
        "premiumIndex": [
            {"symbol": "BTCUSDT", "lastFundingRate": "0.024", "markPrice": "100.15"},
            {"symbol": "ETHUSDT", "lastFundingRate": "0.00008", "markPrice": "200.30"},
        ],
        "fundingInfo": [{"symbol": "BTCUSDT", "fundingIntervalHours": 4}],
        "bookTicker": {"symbol": "USDCUSDT", "bidPrice": "1.0014", "askPrice": "1.0016"},
    }


def telemetry(now_ms=GEN):
    data = feeds()

    def get(url, *, params, timeout):
        return data[urlsplit(url).path.rsplit("/", 1)[-1]]

    def post(url, *, json, timeout):
        return data[json.get("dex", "hyperliquid")]

    return spine.build_snapshot(get=get, post=post, now_ms=now_ms, include_bybit=False)


def venue_states(**overrides):
    return [replace(VenueState(name, D("100000"), D("1000")), **overrides.get(name, {})) for name in VENUES]


def budgets():
    return [SleeveBudget(s, D("50000"), D("20000"), D("20000"), D("5"), frozenset(VENUES)) for s in SLEEVES]


def exposures():
    return {s: orch.SleeveExposure({}, D("0")) for s in SLEEVES}


def mm(intent_id, venue="hyperliquid", symbol="BTC", side="sell", qty="5", mid="100", **kw):
    return SleeveIntent(intent_id, "prop_mm", venue, symbol, side, D(qty), D(mid), D(mid), **kw)


def core(intent_id, venue="binance", symbol="BTCUSDT", side="buy", qty="4", mid="100.15", **kw):
    return SleeveIntent(intent_id, "hedge_fund_core", venue, symbol, side, D(qty), D(mid), D(mid), **kw)


def cycle(**overrides):
    inputs = {
        "now_ms": NOW, "isolation": ISOLATION, "telemetry_snapshot": telemetry(), "venue_states": venue_states(),
        "sleeve_budgets": budgets(), "sleeve_exposures": exposures(), "mm_intents": [mm("mm-1")],
        "core_intents": [core("core-1")], "fee_bp_by_venue": FEES,
    }
    return orch.run_multi_exec_cycle(**(inputs | overrides))


def arb_ids(snapshot):
    ids = set()
    for order in snapshot["external_orders"]:
        ids |= {i for i in order["source_intent_ids"] if i.startswith("arb-")}
    for fill in snapshot["internal_crosses"]:
        ids |= {i for i in (fill["buy_intent_id"], fill["sell_intent_id"]) if i.startswith("arb-")}
    return ids


def reasons(snapshot):
    return {(r["intent_id"], r["reason"]) for r in snapshot["rejections"]}


# --- safety -------------------------------------------------------------------------------------


def test_modules_are_paper_only_and_import_no_live_or_network_code():
    assert orch.PAPER_SHADOW_ONLY is True and orch.LIVE_ORDER_CAPABLE is False
    assert orch.SCHEMA == "apex.portfolio_multi_exec.v1"
    for path in (Path(orch.__file__), ROOT / "scripts" / "run_portfolio_multi_exec.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        assert not any(name.startswith(("apex.live", "apex.desk", "urllib", "socket", "http", "requests",
                                        "ccxt", "web3", "eth_account")) for name in imported), path
    assert "time" not in {
        alias.name for node in ast.walk(ast.parse(Path(orch.__file__).read_text(encoding="utf-8")))
        if isinstance(node, ast.Import) for alias in node.names
    }


@pytest.mark.parametrize("now_ms", [None, True, -1, 1.5, "1"])
def test_cycle_requires_an_explicit_integer_clock(now_ms):
    with pytest.raises(ValueError):
        cycle(now_ms=now_ms)


# --- end-to-end internal crossing ---------------------------------------------------------------


def test_end_to_end_arb_mm_core_cross_internally_with_exact_conservation():
    snap = cycle()
    assert snap["schema"] == orch.SCHEMA
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["three_plane_isolated"] is True
    assert snap["telemetry_sha12"] == telemetry()["snapshot_sha256"][:12]
    assert snap["arb_summary"]["pairs"] == 1 and snap["arb_summary"]["families"]["funding_carry"]["planned"] == 1

    crosses = {(c["venue"], c["symbol"]): c for c in snap["internal_crosses"]}
    hl, bn = crosses[("hyperliquid", "BTC")], crosses[("binance", "BTCUSDT")]
    # Negative HL-minus-Binance funding spread: arb buys HL perp and sells the Binance hedge.
    assert (hl["buy_sleeve"], hl["sell_sleeve"]) == ("cross_venue_arb", "prop_mm")
    assert (bn["buy_sleeve"], bn["sell_sleeve"]) == ("hedge_fund_core", "cross_venue_arb")
    assert (D(hl["qty"]), D(hl["exec_px"]), D(hl["notional_usd"])) == (D("5"), D("100"), D("500"))
    assert (D(bn["qty"]), D(bn["exec_px"]), D(bn["notional_usd"])) == (D("4"), D("100.15"), D("400.60"))
    assert D(hl["saved_fee_usd"]) == D("500") * D("0.00045") * 2
    assert D(bn["saved_fee_usd"]) == D("400.60") * D("0.0005") * 2

    # Arb legs: 1000 USD each; qty = notional / ref_px rounded down to 1e-8.
    arb_qty = {("hyperliquid", "BTC"): D("10"), ("binance", "BTCUSDT"): D("9.98502246")}
    external = {(o["venue"], o["symbol"]): o for o in snap["external_orders"]}
    assert D(external[("hyperliquid", "BTC")]["qty"]) == arb_qty[("hyperliquid", "BTC")] - D("5")
    assert D(external[("binance", "BTCUSDT")]["qty"]) == arb_qty[("binance", "BTCUSDT")] - D("4")
    assert D(external[("hyperliquid", "BTC")]["limit_px"]) == D("100") * D("1.0010")
    assert D(external[("binance", "BTCUSDT")]["limit_px"]) == D("100.15") * D("0.9990")
    assert len(snap["external_orders"]) == 2

    k = snap["kpis"]
    gross = D("10") * D("100") + D("9.98502246") * D("100.15") + D("500") + D("400.60")
    crossed = 2 * (D("500") + D("400.60"))
    assert D(k["gross_accepted_notional_usd"]) == gross
    assert D(k["internal_crossed_notional_usd"]) == crossed
    assert D(k["internal_matched_notional_usd"]) == crossed / 2
    assert D(k["internal_crossed_notional_usd"]) + D(k["external_routed_notional_usd"]) == gross
    assert D(k["estimated_fee_savings_usd"]) == D(hl["saved_fee_usd"]) + D(bn["saved_fee_usd"]) > 0
    assert D(k["crossing_efficiency_pct"]) == (crossed / gross * 100).quantize(D("0.0001"))

    sleeves = snap["sleeve_summary"]
    assert sleeves["cross_venue_arb"]["accepted_count"] == 2
    assert D(sleeves["cross_venue_arb"]["crossed_notional_usd"]) == crossed / 2
    assert D(sleeves["prop_mm"]["crossed_notional_usd"]) == D("500")
    assert D(sleeves["prop_mm"]["external_notional_usd"]) == 0
    assert sleeves["hedge_fund_core"]["mode"] == "NORMAL"
    assert sum(D(s["crossed_notional_usd"]) + D(s["external_notional_usd"]) for s in sleeves.values()) == gross
    venue = snap["venue_summary"]["hyperliquid"]
    assert venue == {"health": "up", "margin_tier": "GREEN", "margin_use_pct": "1.00", "external_order_count": 1}


def test_demo_cross_samples_take_the_other_side_of_the_arb_pair():
    arb_intents, refusals, _ = orch.translate_arb_plan(orch.plan_arb(telemetry(), now_ms=NOW))
    assert refusals == [] and len(arb_intents) == 2
    mm_demo, core_demo = orch.demo_cross_intents(arb_intents)
    assert [i.sleeve for i in mm_demo] == ["prop_mm"] and [i.sleeve for i in core_demo] == ["hedge_fund_core"]
    snap = cycle(mm_intents=mm_demo, core_intents=core_demo, demo_simulation=True)
    assert snap["demo_simulation"] is True
    assert len(snap["internal_crosses"]) == 2 and D(snap["kpis"]["estimated_fee_savings_usd"]) > 0
    assert snap["sleeve_summary"]["prop_mm"]["sources"] == ["paper_simulation"]
    assert snap["sleeve_summary"]["cross_venue_arb"]["sources"] == ["telemetry_spine"]


# --- three-plane isolation ----------------------------------------------------------------------


@pytest.mark.parametrize("isolation", [
    PlaneIsolationConfig(APEX_ADDR, intafaced_builder_address=APEX_ADDR),
    PlaneIsolationConfig(APEX_ADDR, intafaced_builder_address=" " + APEX_ADDR.upper() + " "),
    PlaneIsolationConfig(APEX_ADDR, apex_account_mode="standard", intafaced_builder_address=BUILDER_ADDR),
    PlaneIsolationConfig("not-an-address", intafaced_builder_address=BUILDER_ADDR),
])
def test_isolation_config_violation_fails_closed(isolation):
    with pytest.raises(ThreePlaneIsolationError):
        cycle(isolation=isolation)


def test_customer_order_metadata_anywhere_fails_closed():
    with pytest.raises(ThreePlaneIsolationError):
        cycle(mm_intents=[mm("mm-1", metadata={"customer_order_id": "c-1"})])
    with pytest.raises(ThreePlaneIsolationError):
        cycle(core_intents=[core("core-1", reduce_only=True, metadata={"nested": [{"retailFlow": 1}]})])
    poisoned = telemetry()
    poisoned["errors"] = [{"source": "x", "error": "y", "user_orders": []}]
    with pytest.raises(ThreePlaneIsolationError):
        cycle(telemetry_snapshot=poisoned)
    with pytest.raises(ThreePlaneIsolationError):
        cycle(oev_snapshot={"schema": "apex.oev_oracle.v1", "client_funds": "1"})


# --- venue margin / health gates ----------------------------------------------------------------


@pytest.mark.parametrize("override, reason", [
    ({"margin_tier": "RED"}, "margin_tier"),
    ({"margin_tier": "BLACK"}, "margin_tier"),
    ({"health": "HALTED"}, "venue_health"),
])
def test_red_black_or_halted_venue_blocks_all_openings_but_never_reductions(override, reason):
    snap = cycle(
        venue_states=venue_states(hyperliquid=override),
        mm_intents=[mm("mm-open"), mm("mm-reduce", side="buy", qty="1", reduce_only=True)],
        core_intents=[core("core-open", venue="hyperliquid", symbol="BTC", side="buy", qty="2", mid="100"),
                      core("core-reduce", venue="hyperliquid", symbol="BTC", side="sell", qty="3", mid="100",
                           reduce_only=True)],
    )
    got = reasons(snap)
    assert ("mm-open", reason) in got and ("core-open", reason) in got
    hl_leg = next(r for r in snap["rejections"] if r["sleeve"] == "cross_venue_arb" and r["reason"] == reason)
    assert hl_leg["intent_id"].startswith("arb-")
    # Pair atomicity: the healthy Binance leg is dropped too, never left legged.
    assert not arb_ids(snap)
    assert any(r["stage"] == "pair_atomicity" and r["reason"] == "pair_leg_rejected" for r in snap["rejections"])
    assert snap["accepted_reductions"] == ["core-reduce", "mm-reduce"]
    crossed = snap["internal_crosses"]
    assert len(crossed) == 1 and {crossed[0]["buy_intent_id"], crossed[0]["sell_intent_id"]} == {"mm-reduce", "core-reduce"}
    assert D(crossed[0]["qty"]) == 1


def test_amber_scaling_one_arb_leg_drops_the_whole_pair():
    snap = cycle(venue_states=venue_states(binance={"margin_tier": "AMBER"}), mm_intents=[], core_intents=[])
    assert not arb_ids(snap)
    assert any(r["reason"] == "pair_leg_scaled" for r in snap["rejections"])
    assert any(w["code"] == "arb_pair_dropped" for w in snap["warnings"])


# --- OEV risk -----------------------------------------------------------------------------------


def test_oev_crit_blocks_openings_on_the_asset_but_passes_reductions():
    oev = {"schema": "apex.oev_oracle.v1", "generated_ms": GEN, "status": "CRIT",
           "assets": [{"asset": "BTC", "status": "CRIT"}, {"asset": "ETH", "status": "OK", "dispersion_bp": "3"}]}
    snap = cycle(
        oev_snapshot=oev,
        mm_intents=[mm("mm-open"), mm("mm-eth", symbol="ETH", side="buy", qty="1", mid="200"),
                    mm("mm-reduce", side="buy", qty="1", reduce_only=True)],
        core_intents=[core("core-reduce", side="sell", qty="2", reduce_only=True)],
    )
    got = reasons(snap)
    assert ("mm-open", "oev_risk_block") in got
    assert not arb_ids(snap)  # both BTC legs (HL BTC + Binance BTCUSDT) are the same asset
    assert {"mm-eth"} <= {i for o in snap["external_orders"] for i in o["source_intent_ids"]}
    assert snap["accepted_reductions"] == ["core-reduce", "mm-reduce"]
    assert any(w["code"] == "oev_risk_block" and w["asset"] == "BTC" for w in snap["warnings"])


def test_oev_high_dispersion_on_one_venue_blocks_only_that_venue():
    oev = {"schema": "apex.oev_oracle.v1", "generated_ms": GEN,
           "alerts": [{"symbol": "BTCUSDT", "venue": "binance", "dispersion_bp": 75.5}]}
    snap = cycle(oev_snapshot=oev, mm_intents=[mm("mm-open")], core_intents=[core("core-open")])
    got = reasons(snap)
    assert ("core-open", "oev_risk_block") in got and ("mm-open", "oev_risk_block") not in got


@pytest.mark.parametrize("oev", [
    "corrupt", [], {"schema": "apex.other.v1"}, {"generated_ms": GEN - 10_000_000},
    {"generated_ms": NOW + 1}, {"generated_ms": True}, {"status": "CRIT"},
    {"assets": [{"status": "CRIT"}]}, {"assets": "BTC"},
])
def test_malformed_stale_or_unscoped_oev_blocks_every_opening_but_not_reductions(oev):
    snap = cycle(oev_snapshot=oev, core_intents=[core("core-reduce", side="sell", qty="2", reduce_only=True)])
    assert ("mm-1", "oev_risk_block_all") in reasons(snap)
    assert not arb_ids(snap)
    assert snap["accepted_reductions"] == ["core-reduce"]


# --- telemetry failures -------------------------------------------------------------------------


def _tampered():
    snap = telemetry()
    snap["generated_ms"] = GEN + 1
    return snap


def _nan():
    snap = telemetry()
    snap["usdc_usdt_mid"] = float("nan")
    return snap


@pytest.mark.parametrize("make, reason", [
    (lambda: None, "telemetry_malformed_snapshot"),
    (lambda: "garbage", "telemetry_malformed_snapshot"),
    (lambda: {"schema": "apex.telemetry_spine.v0"}, "telemetry_schema_mismatch"),
    (_tampered, "telemetry_snapshot_hash_mismatch"),
    (lambda: telemetry(now_ms=GEN - 120_000), "telemetry_stale_snapshot"),
    (_nan, "telemetry_malformed_snapshot"),
    (lambda: stamp_snapshot({**telemetry(), "funding_spreads": "x"}), "telemetry_malformed_snapshot"),
])
def test_missing_stale_or_corrupt_telemetry_yields_no_arb_but_reductions_route(make, reason):
    snap = cycle(
        telemetry_snapshot=make(),
        mm_intents=[mm("mm-reduce", side="buy", qty="1", reduce_only=True)],
        core_intents=[core("core-open", venue="hyperliquid", symbol="BTC", side="sell", qty="1", mid="100")],
    )
    assert snap["arb_summary"]["intents"] == 0 and not arb_ids(snap)
    assert any(r["stage"] == "arb_router" and r["reason"] == reason for r in snap["rejections"])
    assert snap["accepted_reductions"] == ["mm-reduce"]
    assert snap["kpis"]["internal_cross_count"] == 1


def test_opening_with_a_mid_that_disagrees_with_a_reduction_is_refused_not_the_reduction():
    snap = cycle(mm_intents=[], core_intents=[
        core("core-reduce", venue="hyperliquid", symbol="BTC", side="sell", qty="1", mid="101", reduce_only=True),
    ])
    assert snap["accepted_reductions"] == ["core-reduce"]
    assert any(r["reason"] == "mid_conflicts_with_reduction" and r["intent_id"].startswith("arb-")
               for r in snap["rejections"])
    assert not arb_ids(snap)


def test_malformed_and_mislabelled_caller_intents_are_rejected_at_intake():
    snap = cycle(
        mm_intents=[mm("bad", qty="0"), core("wrong-sleeve"), {"not": "an intent"}],
        core_intents=[core("dup"), core("dup", qty="1")],
    )
    got = reasons(snap)
    assert {("bad", "invalid_intent"), ("wrong-sleeve", "sleeve_source_mismatch"), (None, "invalid_intent"),
            ("dup", "duplicate_intent_id")} <= got
    with pytest.raises(ValueError):
        cycle(venue_states=venue_states() + venue_states()[:1])
    with pytest.raises(ValueError):
        cycle(fee_bp_by_venue={"hyperliquid": D("NaN")})
    with pytest.raises(ValueError):
        cycle(fee_bp_by_venue={"hyperliquid": True})


def test_translation_rounds_qty_down_and_refuses_unpriced_legs():
    plan = orch.plan_arb(telemetry(), now_ms=NOW)
    leg = plan.intents[1]
    unpriced = replace(plan, intents=(plan.intents[0], replace(leg, ref_px=None)))
    intents, refusals, pair_of = orch.translate_arb_plan(unpriced)
    assert refusals == [{"intent_id": leg.intent_id, "sleeve": leg.sleeve, "reason": "missing_or_invalid_ref_px"}]
    assert pair_of[leg.intent_id] == leg.pair_id
    tiny = replace(plan, intents=(replace(leg, notional_usd=D("0.000000001")),))
    assert orch.translate_arb_plan(tiny)[1][0]["reason"] == "qty_rounds_to_zero"
    with pytest.raises(ValueError):
        orch.MultiExecRouterConfig(slippage_guard=D("1"))
    with pytest.raises(ValueError):
        orch.MultiExecRouterConfig(qty_quantum=D("Infinity"))


# --- determinism and viewer safety --------------------------------------------------------------


def test_snapshot_is_deterministic_hash_stamped_and_masks_addresses():
    first, second = cycle(), cycle()
    assert first == second
    assert first["snapshot_sha256"] == orch.snapshot_body_digest(first)
    assert re.fullmatch(r"[0-9a-f]{64}", first["snapshot_sha256"])
    text = orch.render_snapshot(first)
    assert not UNMASKED.search(text)
    assert first["isolation"]["apex_trading_address"] == "0x1111…1111"
    assert first["isolation"]["intafaced_builder_address"] == "0x2222…2222"
    assert json.loads(text) == first
    later = cycle(now_ms=NOW + 1)
    assert later["snapshot_sha256"] != first["snapshot_sha256"]


def test_mask_addresses_masks_keys_values_and_leaves_hashes():
    digest = "ab" * 32
    masked = orch.mask_addresses({APEX_ADDR: [f"to {BUILDER_ADDR}", digest], "n": 1})
    assert not UNMASKED.search(json.dumps(masked)) and masked["0x1111…1111"][1] == digest


# --- CLI ----------------------------------------------------------------------------------------


def _cli():
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_portfolio_multi_exec", ROOT / "scripts" / "run_portfolio_multi_exec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_writes_the_snapshot_atomically(tmp_path, capsys, monkeypatch):
    cli = _cli()
    assert cli.PAPER_SHADOW_ONLY is True and cli.LIVE_ORDER_CAPABLE is False
    tele = tmp_path / "telemetry_spine.json"
    tele.write_text(json.dumps(telemetry()), encoding="utf-8")
    out = tmp_path / "state" / "portfolio_multi_exec.json"
    argv = ["--telemetry", str(tele), "--oev", str(tmp_path / "absent.json"), "--out", str(out),
            "--demo-cross", "--now-ms", str(NOW)]
    assert cli.main(argv) == 0
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["schema"] == orch.SCHEMA and snap["demo_simulation"] is True
    assert snap["snapshot_sha256"] == orch.snapshot_body_digest(snap)
    assert snap["kpis"]["internal_cross_count"] == 2 and D(snap["kpis"]["estimated_fee_savings_usd"]) > 0
    assert not UNMASKED.search(out.read_text(encoding="utf-8"))
    assert not UNMASKED.search(capsys.readouterr().out)
    assert sorted(p.name for p in out.parent.iterdir()) == ["portfolio_multi_exec.json"]

    # Re-run is byte-identical; a failing replace leaves the old file and no temp file behind.
    before = out.read_bytes()
    assert cli.main(argv) == 0 and out.read_bytes() == before

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(cli.os, "replace", boom)
    with pytest.raises(OSError):
        cli.main(argv[:-2] + ["--now-ms", str(NOW + 5)])
    monkeypatch.undo()
    assert out.read_bytes() == before
    assert sorted(p.name for p in out.parent.iterdir()) == ["portfolio_multi_exec.json"]


def test_cli_fails_closed_on_corrupt_telemetry_and_oev(tmp_path):
    cli = _cli()
    tele = tmp_path / "telemetry_spine.json"
    tele.write_text('{"schema": "apex.telemetry_spine.v1", "x": NaN}', encoding="utf-8")
    oev = tmp_path / "oev.json"
    oev.write_text("{not json", encoding="utf-8")
    out = tmp_path / "out.json"
    assert cli.main(["--telemetry", str(tele), "--oev", str(oev), "--out", str(out), "--now-ms", str(NOW)]) == 0
    snap = json.loads(out.read_text(encoding="utf-8"))
    assert snap["arb_summary"]["intents"] == 0
    assert any(w["code"] == "oev_snapshot_malformed" for w in snap["warnings"])
