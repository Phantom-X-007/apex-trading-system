"""Wave 49 / Squad S4 (Wave 2B — Pure Lane A) comprehensive test suite.

Covers:
  1. Meme Desk (M1–M10) + standalone ``meme_recorder.py`` & ``deployer_graph.py`` +
     ``meme_shield.py`` (<50 ms gatekeeper, $KIMCHI / V2 43-wallet / $LIBRA calibration,
     exact Decimal Solana/bonding-curve cost model).
  2. Complete Detective File (H1–H16) on the strictly legal trading side of Hard Line 1
     + unified Flow Calendar (H9–H13) + Gap G3 H10/H11 causality proof.
  3. Weather Markets (I2: Polymarket + Kalshi public API parsers, NOAA GFS/NBM & ECMWF
     temperature + precipitation ensembles, optional injected public fetcher) +
     TWAP-Follow & Depeg-With-Redemption (closing Gaps G1, G2, G4, G5).
  4. All 15 Cross-Desk Couplings (C01–C15) strictly gated on terminal solo verdicts,
     unblocked defensive risk reductions, ``prefix_sha256`` lookahead-shuffling proofs,
     and sealed ``content_sha256`` / ``snapshot_sha256`` snapshots.
"""
from __future__ import annotations

import ast
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
import socket

import pytest

from apex import couplings_c01_c15 as couplings
from apex import detective_h1_h16 as detective
from apex import master_couplings_engine as mce
from apex import meme_shield as shield
from apex import twap_depeg_engines as td
from apex import weather_markets as wx
from apex.meme_desk import deployer_graph as dgraph
from apex.meme_desk import meme_desk_suite as msuite
from apex.meme_desk import meme_recorder as mrec
from apex.meme_desk import shadow_runner as mshadow
from apex.meme_desk import sniper_engine as msniper

ROOT = Path(__file__).resolve().parents[1]
BASE_MS = 1_796_000_000_000  # 2026-11-30T00:53:20Z
BASE_SLOT = 310_000_000


@pytest.fixture(autouse=True)
def forbid_live_network(monkeypatch):
    def _refuse(*args, **kwargs):
        raise AssertionError("live network I/O is forbidden in Wave 49 Wave 2B offline tests")

    monkeypatch.setattr(socket.socket, "connect", _refuse)


def _assert_no_raw_floats(obj, path: str = "$") -> None:
    assert not isinstance(obj, float), f"raw float leaked at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str)
            _assert_no_raw_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_raw_floats(item, f"{path}[{idx}]")


# ===========================================================================
# 1. Constitutional Flags, AST Isolation & Pre-Registration Doc
# ===========================================================================
OWNED_MODULES = (
    "apex/meme_desk/deployer_graph.py",
    "apex/meme_desk/meme_recorder.py",
    "apex/meme_desk/meme_desk_suite.py",
    "apex/meme_shield.py",
    "apex/detective_h1_h16.py",
    "apex/weather_markets.py",
    "apex/twap_depeg_engines.py",
    "apex/couplings_c01_c15.py",
)

FORBIDDEN_IMPORTS = frozenset({
    "apex.live",
    "ccxt",
    "web3",
    "eth_account",
    "eth_keys",
    "solana",
    "solders",
    "hyperliquid",
    "keyring",
    "mnemonic",
    "ecdsa",
    "urllib",
    "http",
    "requests",
    "httpx",
    "aiohttp",
    "socket",
    "ssl",
})


def test_constitutional_flags_across_all_owned_modules():
    for mod in (dgraph, mrec, msuite, shield, detective, wx, td, couplings):
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
    for mod in (dgraph, mrec, msuite, detective, wx, td, couplings):
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    for mod in (dgraph, mrec, msuite):
        assert mod.MEME_DESK_LIVE_ARMED is False


@pytest.mark.parametrize("rel_path", OWNED_MODULES)
def test_ast_zero_live_key_or_network_imports(rel_path: str):
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top not in FORBIDDEN_IMPORTS, f"{alias.name} in {rel_path}"
                assert not alias.name.startswith("apex.live"), f"{alias.name} in {rel_path}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in FORBIDDEN_IMPORTS, f"{node.module} in {rel_path}"
            assert not node.module.startswith("apex.live"), f"{node.module} in {rel_path}"


def test_preregistration_bundle_doc_present_and_substantial():
    doc = ROOT / "docs" / "pending" / "w49_meme_detective_weather_couplings.md"
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for needle in ("meme_recorder.py", "deployer_graph.py", "H1–H16", "I2", "TWAP-Follow", "Depeg-With-Redemption", "C01–C15", "REGISTRY_TRIALS = 320"):
        assert needle in text


# ===========================================================================
# 2. Deployer Graph (Cross-Chain 3-Hop Reputation DB)
# ===========================================================================
def test_deployer_graph_v2_43_wallet_and_kimchi_seeds_and_3hop_boundary():
    assert len(dgraph.V2_FACTORY_43_SEEDS) == 43
    db = dgraph.DeployerReputationDB(load_default_seeds=True)
    t = shield.Stamp(BASE_SLOT, BASE_MS, 0)

    # Hop 1 -> 2 -> 3 -> 4 chain off V2 factory vault
    db.ingest_funding_edge(dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 10, BASE_MS - 4_000), "e1", "v2_factory_vault_01", "hop1", D("5")))
    db.ingest_funding_edge(dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 9, BASE_MS - 3_500), "e2", "hop1", "hop2", D("4")))
    db.ingest_funding_edge(dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 8, BASE_MS - 3_000), "e3", "hop2", "hop3", D("3")))
    db.ingest_funding_edge(dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 7, BASE_MS - 2_500), "e4", "hop3", "hop4", D("2")))
    # Cross-chain bridge link from Solana hop2 -> Base Clanker deployer
    db.ingest_cross_chain_link(
        dgraph.CrossChainBridgeLink(
            shield.Stamp(BASE_SLOT - 6, BASE_MS - 2_000), "br1", "hop2", "solana", "base_clanker_clone", "base", "wormhole", D("5000")
        )
    )
    db.ingest_launch(dgraph.DeployerLaunchRecord(shield.Stamp(BASE_SLOT - 5, BASE_MS - 1_500), "ln_base", "base_clanker_clone", "CLONECOIN", "base", "clanker"))

    rep_hop3 = db.score_deployer("hop3", t)
    assert rep_hop3.is_factory is True and rep_hop3.network_member is True and rep_hop3.nearest_seed_hops == 3
    assert "V2_FACTORY_43" in rep_hop3.matched_clusters

    rep_hop4 = db.score_deployer("hop4", t)
    assert rep_hop4.network_member is False  # strictly 3-hop bound

    # Cross-chain bridge propagation (hop2 is 2 hops from vault -> base_clanker_clone is 3 hops!)
    rep_base = db.score_deployer("base_clanker_clone", t)
    assert rep_base.is_factory is True and "V2_FACTORY_43" in rep_base.matched_clusters
    assert "base:clanker" in rep_base.cross_chain_venues

    # V4 $KIMCHI seed signature
    rep_kimchi = db.score_deployer("v4_kimchi_deployer_3h", t)
    assert rep_kimchi.is_kimchi_pattern is True and rep_kimchi.reputation_score_0_100 <= D("5")


def test_deployer_graph_dynamic_20_launch_promotion_persistence_causality_and_drift(tmp_path):
    db = dgraph.DeployerReputationDB(load_default_seeds=True)
    t0 = shield.Stamp(BASE_SLOT, BASE_MS, 0)
    db.ingest_funding_edge(dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 100, BASE_MS - 50_000), "pf", "prolific_parent", "fresh_child", D("10")))
    for i in range(20):
        db.ingest_launch(
            dgraph.DeployerLaunchRecord(
                shield.Stamp(BASE_SLOT - 500 + i, BASE_MS - 10 * 86_400_000 + i * 1_000),
                f"prior_{i}",
                "prolific_parent",
                f"MINT_{i}",
                "solana",
                "letsbonk",
            )
        )
    rep_child = db.score_deployer("fresh_child", t0)
    assert rep_child.is_factory is True
    assert rep_child.ancestor_max_launches_30d == 20
    assert "FUNDING_PARENT_30D_FACTORY_THRESHOLD" in rep_child.risk_reasons

    # Export/import JSONL round-trip
    jl = tmp_path / "graph.jsonl"
    assert db.export_jsonl(jl) > 20
    reloaded = dgraph.DeployerReputationDB.import_jsonl(jl)
    assert reloaded.score_deployer("fresh_child", t0).snapshot_sha256 == rep_child.snapshot_sha256

    # Sealed snapshot verification & tamper detection
    snap = db.build_snapshot(t0, wallets=("fresh_child", "v4_kimchi_deployer_3h"))
    _assert_no_raw_floats(snap)
    assert dgraph.verify_deployer_graph_snapshot(snap) is True
    bad = deepcopy(snap)
    bad["seed_wallet_count"] = 1
    assert dgraph.verify_deployer_graph_snapshot(bad) is False

    # Drift hard-blocked
    with pytest.raises(dgraph.DeployerGraphError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        dgraph.GraphFundingEdge(t0, "drift_e", "driftv2_wallet", "dest", D("1"))

    # Causality proof (prefix_sha256 invariant under future factory-link injection)
    stamps = [shield.Stamp(BASE_SLOT + i, BASE_MS + i * 1_000) for i in range(4)]
    edges = [dgraph.GraphFundingEdge(shield.Stamp(BASE_SLOT - 1, BASE_MS - 500), "clean_e", "organic_parent", "target_dev", D("2"))]
    proof = dgraph.prove_deployer_graph_causality(wallet="target_dev", decision_stamps=stamps, cutoff_index=2, edges=edges)
    assert proof["passed"] is True and proof["suffix_changed"] is True


# ===========================================================================
# 3. Standalone Meme Recorder (Multi-Launchpad + First-120s + Hash Chain)
# ===========================================================================
@pytest.mark.parametrize("chain, venue, expected_venue", [
    ("solana", "pump.fun", "pump.fun"),
    ("solana", "bonk.fun", "letsbonk"),
    ("base", "zora.co", "zora"),
    ("base", "clanker", "clanker"),
    ("bsc", "four.meme", "four.meme"),
])
def test_meme_recorder_normalizes_all_five_launchpads_and_chains_hashes(tmp_path, chain, venue, expected_venue):
    rec = mrec.MemeRecorder(tmp_path / f"{expected_venue}.jsonl")
    t0 = shield.Stamp(BASE_SLOT, BASE_MS, 0)
    launch = shield.Launch(t0, f"create_{expected_venue}", f"TOK_{expected_venue}", "clean_dev", D("1000000"), venue=venue, chain=chain, socials_present=True, metadata_quality=D("0.85"))
    auth = shield.Authority(shield.Stamp(BASE_SLOT, BASE_MS + 50, 1), f"auth_{expected_venue}", False, False, True)
    norm_l, report = rec.record_mint(launch, recorded_at=shield.Stamp(BASE_SLOT, BASE_MS + 100, 2), initial_events=(auth,), complete=True)
    assert norm_l.venue == expected_venue
    assert report.allowed is True

    # Event within first-120s succeeds; event at 120,001 ms fails closed
    ok_buy = shield.Buy(shield.Stamp(BASE_SLOT + 10, BASE_MS + 120_000, 0), f"buy_ok_{expected_venue}", "buyer1", D("1000"))
    rec.record_tape_event(norm_l.asset, ok_buy)
    late_buy = shield.Buy(shield.Stamp(BASE_SLOT + 20, BASE_MS + 120_001, 0), f"buy_late_{expected_venue}", "buyer2", D("1000"))
    with pytest.raises(mrec.MemeRecorderError, match="first-120s"):
        rec.record_tape_event(norm_l.asset, late_buy)

    chain_info = rec.verify_chain()
    assert chain_info["verified"] is True and chain_info["row_count"] == 4

    # Reload from disk & verify tamper detection
    rec2 = mrec.MemeRecorder(tmp_path / f"{expected_venue}.jsonl")
    assert rec2.chain_head_sha256 == rec.chain_head_sha256
    raw_lines = (tmp_path / f"{expected_venue}.jsonl").read_text(encoding="utf-8").splitlines()
    raw_lines[0] = raw_lines[0].replace("clean_dev", "tampr_dev")
    (tmp_path / f"{expected_venue}.jsonl").write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    with pytest.raises(mrec.MemeRecorderError, match="tampered"):
        rec2.verify_chain()


def test_meme_recorder_causality_proof_and_deployer_db_integration(tmp_path):
    t0 = shield.Stamp(BASE_SLOT, BASE_MS, 0)
    launch = shield.Launch(t0, "c_mint", "CAUSALCOIN", "clean_dev", D("1000"), venue="pump.fun", chain="solana", socials_present=True, metadata_quality=D("0.90"))
    events = (
        shield.Authority(shield.Stamp(BASE_SLOT, BASE_MS + 50, 1), "a1", False, False, True),
        shield.Buy(shield.Stamp(BASE_SLOT + 1, BASE_MS + 400, 0), "b1", "buyer1", D("20")),
        shield.Buy(shield.Stamp(BASE_SLOT + 4, BASE_MS + 1_600, 0), "b2", "buyer2", D("30")),
    )
    stamps = (
        shield.Stamp(BASE_SLOT + 1, BASE_MS + 500, 0),
        shield.Stamp(BASE_SLOT + 2, BASE_MS + 900, 0),
        shield.Stamp(BASE_SLOT + 6, BASE_MS + 2_500, 0),
        shield.Stamp(BASE_SLOT + 8, BASE_MS + 3_500, 0),
    )
    proof = mrec.prove_recorder_causality(tmp_path, launch, events, stamps, cutoff_index=2)
    assert proof["passed"] is True and proof["suffix_changed"] is True


# ===========================================================================
# 4. Meme Shield (<50 ms Gatekeeper, Calibration, Cost Model) & M1–M10 Suite
# ===========================================================================
def test_meme_shield_calibration_kimchi_v2_libra_and_monotonicity():
    cal = shield.run_shield_calibration_suite()
    _assert_no_raw_floats(cal)
    assert cal["all_passed"] is True
    assert all(cal["checks"].values())

    # 24h death share falls as Meme Shield score rises
    outcomes = [
        *[(4, True)] * 9, (4, False),          # low band: 90% dead
        *[(9, True)] * 5, *[(9, False)] * 5,   # mid band: 50% dead
        *[(12, True)] * 1, *[(12, False)] * 9, # high band: 10% dead
    ]
    mono = shield.calibrate_survival_monotonicity(outcomes)
    assert mono["monotonic_death_fall"] is True
    assert D(mono["death_rate_by_band"]["low_0_7"]) > D(mono["death_rate_by_band"]["mid_8_10"]) > D(mono["death_rate_by_band"]["high_11_12"])


def test_solana_meme_exact_decimal_cost_model():
    buy_cost = shield.compute_solana_meme_cost(
        side="buy",
        order_sol=D("0.50"),
        virtual_sol_reserves=D("30"),
        virtual_token_reserves=D("1000000000"),
        priority_fee_sol=D("0.0005"),
        jito_tip_sol=D("0.005"),
        launchpad_fee_bp=D("100"),
    )
    assert buy_cost.launchpad_fee_sol == D("0.005")
    assert buy_cost.curve_impact_sol > D("0")
    assert buy_cost.total_cost_sol == buy_cost.launchpad_fee_sol + buy_cost.priority_fee_sol + buy_cost.jito_tip_sol + buy_cost.curve_impact_sol
    assert buy_cost.effective_price_sol_per_token > buy_cost.spot_price_sol_per_token

    sell_cost = shield.compute_solana_meme_cost(
        side="sell",
        order_sol=D("0.50"),
        virtual_sol_reserves=D("30"),
        virtual_token_reserves=D("1000000000"),
    )
    assert sell_cost.effective_price_sol_per_token < sell_cost.spot_price_sol_per_token


def test_meme_desk_suite_m1_to_m10_snapshot_and_causality():
    snap = msuite.build_meme_desk_suite_snapshot(base_ms=BASE_MS, base_slot=BASE_SLOT)
    _assert_no_raw_floats(snap)
    assert msuite.verify_meme_desk_suite_snapshot(snap) is True

    evals = snap["evaluations"]
    assert evals["M1"]["active"] is True and evals["M1"]["details"]["within_50ms_budget"] is True
    # M2 latency-gated: OFF when median exit >= dump, ON when faster!
    assert evals["M2_slow_gated_off"]["active"] is False and evals["M2_slow_gated_off"]["details"]["speed_qualified"] is False
    assert evals["M2_fast_qualified"]["active"] is True and evals["M2_fast_qualified"]["details"]["speed_qualified"] is True
    assert evals["M3"]["active"] is True
    assert evals["M4"]["active"] is True
    assert evals["M5"]["active"] is True and evals["M5"]["signal"]["side"] == "short"
    assert evals["M7"]["active"] is True and evals["M7"]["signal"]["strategy"] == "M7"
    assert evals["M8"]["active"] is True and evals["M8"]["details"]["cex_exchange"] == "binance"
    assert evals["M9"]["active"] is True and evals["M9"]["signal"]["strategy"] == "M9"
    assert evals["M10"]["active"] is True and evals["M10"]["signal"]["side"] == "short"

    # Tamper breaks verification
    tampered = deepcopy(snap)
    tampered["evaluations"]["M1"]["active"] = False
    assert msuite.verify_meme_desk_suite_snapshot(tampered) is False

    # Replay causality proof
    clean = shield.build_clean_launch_fixture(base_ms=BASE_MS, base_slot=BASE_SLOT)
    t1 = shield.Stamp(BASE_SLOT + 1, BASE_MS + 500, 0)
    t2 = shield.Stamp(BASE_SLOT + 2, BASE_MS + 1_000, 0)
    t3 = shield.Stamp(BASE_SLOT + 3, BASE_MS + 1_500, 0)
    t4 = shield.Stamp(BASE_SLOT + 4, BASE_MS + 2_000, 0)
    batches = [
        mshadow.ReplayBatch(st.ms, (mshadow.MarketTick(
            clean.launch.instrument,
            replace(clean, decision=st),
            mshadow.ExecutableQuote(st, f"q_{i}", D("0.0001"), D("0.00011"), D("100000"), D("100000"), D("1")),
        ),))
        for i, st in enumerate((t1, t2, t3, t4))
    ]
    proof = msuite.prove_meme_desk_causality(batches, cutoff_ms=t2.ms)
    assert proof["passed"] is True


# ===========================================================================
# 5. Complete Detective File (H1–H16) & Unified Flow Calendar (H9–H13)
# ===========================================================================
@pytest.mark.parametrize("hole", detective.ALL_HOLES)
def test_detective_file_every_hole_h1_to_h16_runs_cleanly_zero_floats(hole):
    t = detective.SAMPLE_NOW_MS
    samples = detective.build_sample_inputs(t)
    res = detective.evaluate_hole(hole, samples[hole], now_ms=t)
    _assert_no_raw_floats(res)
    assert res["hole"] == hole and res["hard_line_1_clean"] is True
    assert res["paper_shadow_only"] is True and res["live_order_capable"] is False


def test_detective_file_hard_line_1_refusals_risk_reductions_h1_raw_and_snapshot():
    for forbidden in detective.FORBIDDEN_HARD_LINE_1_ACTIONS:
        with pytest.raises(detective.DetectiveFileError, match="HARD_LINE_1_VIOLATION_REFUSED"):
            detective.enforce_hard_line_1_intent(forbidden)

    # Risk reductions are NEVER blocked
    rr = detective.evaluate_hole("H2", {}, now_ms=detective.SAMPLE_NOW_MS, action_override="COVER_INTO_DUMP")
    assert rr["risk_reduction_immune"] is True and rr["action"] == "COVER_INTO_DUMP"

    # Drift hard-blocked
    with pytest.raises(detective.DetectiveFileError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        detective.evaluate_hole("H5", {"coin": "DRIFT", "telemetry_timestamp_ms": detective.SAMPLE_NOW_MS, "cex_funding_rate": D("0.005"), "hl_hourly_funding_rate": D("0.0001")}, now_ms=detective.SAMPLE_NOW_MS)

    # Raw H1 wash window (Gotbit + circular A->B->A + shared funder + flat holders + round repeats)
    t0 = shield.Stamp(BASE_SLOT, BASE_MS, 0)
    prev_w = shield.WashWindow(shield.Stamp(BASE_SLOT + 2, BASE_MS + 1_000), "w_prev", BASE_MS, 15)
    trades = (
        shield.WashTrade(shield.Stamp(BASE_SLOT + 3, BASE_MS + 1_100), "wt1", "wA", "wB", D("10")),
        shield.WashTrade(shield.Stamp(BASE_SLOT + 3, BASE_MS + 1_200), "wt2", "wB", "wA", D("10")),
        shield.WashTrade(shield.Stamp(BASE_SLOT + 3, BASE_MS + 1_300), "wt3", "wA", "wB", D("10")),
    )
    xfers = (
        shield.Transfer(shield.Stamp(BASE_SLOT + 3, BASE_MS + 1_400), "xf1", "wA", "wB", D("5")),
        shield.Transfer(shield.Stamp(BASE_SLOT + 4, BASE_MS + 1_500), "xf2", "wB", "wA", D("5")),
    )
    cur_w = shield.WashWindow(shield.Stamp(BASE_SLOT + 5, BASE_MS + 2_000), "w_cur", prev_w.at.ms, 15, trades, xfers)
    links = (
        shield.FundingLink(t0, "fl1", "mm_funder", "wA"),
        shield.FundingLink(t0, "fl2", "mm_funder", "wB"),
    )
    raw_h1 = detective.evaluate_h1_raw_wash_window(
        cur_w.at, prev_w, cur_w, links, shield.WashStatus(cur_w.at, "gotbit", ceased=False, busted_market_maker=True), perp_listed=True
    )
    assert raw_h1["action"] == "SHORT_PERP_AND_BLACKLIST" and raw_h1["blacklist"] is True and raw_h1["short_signal"] is True

    # Full H1–H16 sealed snapshot + causality across all 16 holes + Flow Calendar (Gap G3)
    snap = detective.build_detective_h1_h16_snapshot()
    _assert_no_raw_floats(snap)
    assert detective.verify_detective_h1_h16_snapshot(snap) is True
    assert snap["causality_summary"]["all_passed"] is True and snap["causality_summary"]["holes_verified"] == 16
    assert snap["unified_flow_calendar"]["holes_present"] == ["H10", "H11", "H12", "H13", "H9"]
    assert len(snap["unified_flow_calendar"]["m8_upbit_listing_feeds"]) == 1

    bad = deepcopy(snap)
    bad["holes_implemented"] = 15
    assert detective.verify_detective_h1_h16_snapshot(bad) is False


# ===========================================================================
# 6. Weather Markets (I2: Polymarket + Kalshi, Temp + Precip, GFS/NBM/ECMWF)
# ===========================================================================
def test_weather_markets_kalshi_polymarket_fees_and_multi_venue_temp_precip_slate():
    # Exact Kalshi parabolic taker fee: 0.07 * 0.50 * 0.50 = 0.0175 -> ceil to $0.02
    assert wx.compute_kalshi_fee_per_contract(D("0.50"), is_maker=False) == D("0.02")
    assert wx.compute_kalshi_fee_per_contract(D("0.50"), is_maker=True) == D("0.01")

    poly_sf = wx.compute_polymarket_spread_and_fee(D("0.35"), D("0.37"), taker_fee_bp=D("20"))
    assert poly_sf["spread"] == D("0.02") and poly_sf["yes_fee"] == D("0.00074")

    # Deterministic offline multi-venue slate (Polymarket + Kalshi, TMAX_F + PRECIP_IN, GFS + NBM + ECMWF)
    res = wx.fetch_and_price_public_weather_slate(decision_ts_ms=wx.SAMPLE_DECISION_TS_MS)
    _assert_no_raw_floats(res)
    assert wx.verify_public_weather_slate_snapshot(res) is True
    assert res["venues_covered"] == ["kalshi", "polymarket"]
    assert res["metrics_covered"] == ["PRECIP_IN", "TMAX_F"]
    assert res["models_covered"] == ["ECMWF_ENS", "NOAA_GFS", "NOAA_NBM"]
    assert res["slate"]["actionable_trade_count"] >= 3
    for mkt_rep in res["slate"]["markets"]:
        assert D(mkt_rep["ensemble"]["probability_sum"]) == D("1")

    # Tampering breaks content/snapshot seal
    tampered = deepcopy(res)
    tampered["venues_covered"] = ["polymarket"]
    assert wx.verify_public_weather_slate_snapshot(tampered) is False


def test_weather_markets_optional_injected_public_fetcher_path():
    t = wx.SAMPLE_DECISION_TS_MS
    run_iso = "2026-11-29T06:00:00Z"
    payloads = {
        "https://api.elections.kalshi.com/trade-api/v2/markets?event=KXHIGHNY": {
            "event_ticker": "KXHIGHNY-INJ",
            "station_id": "KNYC",
            "metric": "TMAX_F",
            "target_date_utc": "2026-11-29",
            "settlement_ts_ms": t + 12 * 3_600_000,
            "markets": [
                {"ticker": "B70", "lower_bound": None, "upper_bound": "70", "yes_bid_cents": 15, "yes_ask_cents": 17, "no_ask_cents": 85, "yes_liquidity_usd": "800", "no_liquidity_usd": "800", "quote_ts_ms": t - 3_000},
                {"ticker": "A70", "lower_bound": "70", "upper_bound": None, "yes_bid_cents": 81, "yes_ask_cents": 83, "no_ask_cents": 19, "yes_liquidity_usd": "800", "no_liquidity_usd": "800", "quote_ts_ms": t - 3_000},
            ],
        },
        "https://ensemble-api.open-meteo.com/v1/ensemble?models=gfs_seamless": {
            "model_name": "NOAA_GFS",
            "station_id": "KNYC",
            "metric": "TMAX_F",
            "forecast_run_utc": run_iso,
            "target_date_utc": "2026-11-29",
            "member_values": ["66"] * 25 + ["72"] * 6,
            "weight": "1",
        },
    }
    res = wx.fetch_and_price_public_weather_slate(
        decision_ts_ms=t,
        fetcher=lambda url: payloads[url],
        public_specs=[{
            "venue": "kalshi",
            "market_url": "https://api.elections.kalshi.com/trade-api/v2/markets?event=KXHIGHNY",
            "forecast_urls": ["https://ensemble-api.open-meteo.com/v1/ensemble?models=gfs_seamless"],
        }],
    )
    assert res["data_origin"] == "public_api_injected_fetcher"
    assert wx.verify_public_weather_slate_snapshot(res) is True
    assert res["slate"]["actionable_trade_count"] >= 1


# ===========================================================================
# 7. TWAP-Follow & Depeg-With-Redemption (Gaps G1, G2, G4, G5)
# ===========================================================================
def test_twap_follow_g1_causal_fill_reconstruction_g5_vetoes_and_c04():
    fx = td.build_sample_twap_and_depeg_fixtures(BASE_MS)
    decl = fx["twap_declaration"]
    fills = fx["twap_child_fills"]  # f1 (-300s, 100k), f2 (-60s, 100k), f3 (+300s FUTURE, 200k)
    statuses = (*fx["twap_status_events"], td.TwapStatusEvent("s_future_cancel", decl.twap_id, BASE_MS + 60_000, "CANCELLED"))

    # At BASE_MS: f3 and s_future_cancel MUST NOT be visible! Executed = 200k, remaining = 1,000,000, status = ACTIVE
    st = td.reconstruct_twap_state_at(decl, fills, statuses, now_ms=BASE_MS)
    assert st.visible is True and st.status_at_t == "ACTIVE"
    assert st.executed_notional_at_t == D("200000") and st.remaining_notional_at_t == D("1000000")

    # Clean TWAP follow passes
    res = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, child_fills=fills, status_events=statuses, veto_telemetry=fx["twap_veto_telemetry"])
    _assert_no_raw_floats(res)
    assert res["action"] == "FOLLOW_TWAP_LONG" and res["direction"] == 1 and D(res["approved_notional_usd"]) > D("0")

    # G5 vetoes: O4 ALERT blocks; O4 WATCH halves size; H1 >= 0.40 blocks; O2 opposing >= 0.50 blocks
    res_o4_alert = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, child_fills=fills, veto_telemetry=td.TwapVetoTelemetry(BASE_MS - 1_000, o4_state="ALERT"))
    assert res_o4_alert["action"] == "SKIP" and any("O4_MANIPULATION_VETO" in r for r in res_o4_alert["reject_reasons"])

    res_o4_watch = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, child_fills=fills, veto_telemetry=td.TwapVetoTelemetry(BASE_MS - 1_000, o4_state="WATCH"))
    assert res_o4_watch["action"] == "FOLLOW_TWAP_LONG" and D(res_o4_watch["approved_notional_usd"]) == D(res["approved_notional_usd"]) / D("2")

    res_h1 = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, child_fills=fills, veto_telemetry=td.TwapVetoTelemetry(BASE_MS - 1_000, h1_wash_score_0_1=D("0.40")))
    assert res_h1["action"] == "SKIP" and "H1_WASH_VOLUME_VETO" in res_h1["reject_reasons"]

    res_o2 = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, child_fills=fills, veto_telemetry=td.TwapVetoTelemetry(BASE_MS - 1_000, o2_cascade_pressure_0_1=D("0.55"), o2_cascade_direction=-1))
    assert res_o2["action"] == "SKIP" and "O2_LIQUIDATION_CASCADE_VETO" in res_o2["reject_reasons"]

    # Risk reductions are NEVER blocked
    rr = td.evaluate_twap_follow_causal(decl, now_ms=BASE_MS, reduce_only=True)
    assert rr["risk_reduction_immune"] is True and rr["action"] == "REDUCE_ONLY"

    # C04 veto fires against SHORT fade into BUY TWAP
    c04 = td.evaluate_c04_twap_fade_veto_causal(coin="SOL", proposed_fade_direction=-1, now_ms=BASE_MS, declarations=(decl,), child_fills=fills, status_events=statuses)
    assert c04["veto"] is True and c04["risk_reduction_immune"] is True


def test_depeg_with_redemption_g4_haircut_irr_hard_refusals_c06_and_post_entry_exit():
    fx = td.build_sample_twap_and_depeg_fixtures(BASE_MS)
    obs, rail = fx["depeg_observation"], fx["depeg_rail"]

    # Clean < 0.97 depeg with verified on-chain 1.00 PSM redemption passes + C06 carry bonus
    res = td.evaluate_depeg_with_redemption(obs, rail, now_ms=BASE_MS)
    _assert_no_raw_floats(res)
    assert res["action"] == "BUY_DEPEG_AND_REDEEM_WITH_CARRY"
    assert D(res["counterparty_haircut_bp"]) == D("50")
    assert D(res["parity_equation_per_unit"]["parity_margin_pi"]) > D("0")
    assert D(res["simple_recovery_apr"]) > D("0") and D(res["compounded_recovery_irr"]) > D(res["simple_recovery_apr"])
    assert res["coupling6_distress_carry"]["enabled"] is True

    # Price >= 0.97 skips cleanly
    no_depeg = td.evaluate_depeg_with_redemption(replace(obs, executable_ask_price=D("0.97")), rail, now_ms=BASE_MS)
    assert no_depeg["action"] == "SKIP" and "PRICE_NOT_BELOW_DEPEG_THRESHOLD" in no_depeg["reject_reasons"]

    # Hard refusals (NEVER overridden even with deep discount 0.40 and extreme negative funding!)
    deep_obs = replace(obs, executable_ask_price=D("0.40"), perp_funding_rate_hourly=D("-0.005"))
    hard_refusal_rails = [
        replace(rail, rail_kind="ALGORITHMIC_UNBACKED"),
        replace(rail, verified_onchain=False),
        replace(rail, caller_eligible=False),
        replace(rail, evidence_sha256="short"),
        replace(rail, contract_address="0x" + "0" * 40),
        replace(rail, redemption_paused=True),
        replace(rail, backing_ratio=D("0.98")),
        replace(rail, redemption_days=D("15")),
    ]
    for bad_rail in hard_refusal_rails:
        out = td.evaluate_depeg_with_redemption(deep_obs, bad_rail, now_ms=BASE_MS)
        assert out["action"] == "REJECT_INSOLVENT_OR_UNVERIFIED"
        assert out["approved_spot_notional_usd"] == "0"
        assert out["coupling6_distress_carry"]["enabled"] is False

    # Post-entry pause or backing < 1.00 triggers immediate unblocked risk reduction (no averaging down)
    post_exit = td.evaluate_depeg_post_entry_risk(replace(rail, redemption_paused=True), now_ms=BASE_MS, open_position_notional_usd=D("5000"))
    assert post_exit["must_reduce_immediately"] is True
    assert post_exit["action"] == "REDUCE_IMMEDIATELY_DO_NOT_WAIT_FOR_PAR"
    assert post_exit["risk_reduction_immune"] is True and post_exit["no_averaging_down"] is True

    # Unified snapshot + G1 & G2 causality proofs + tamper test
    snap = td.build_twap_depeg_snapshot(now_ms=BASE_MS)
    _assert_no_raw_floats(snap)
    assert td.verify_twap_depeg_snapshot(snap) is True
    assert snap["causality_proofs"]["g1_twap_fill_log"]["passed"] is True
    assert snap["causality_proofs"]["g2_depeg_redemption"]["passed"] is True
    bad = deepcopy(snap)
    bad["gaps_closed"] = ["G1"]
    assert td.verify_twap_depeg_snapshot(bad) is False


# ===========================================================================
# 8. All 15 Cross-Desk Couplings (C01–C15) — Solo-Verdict Gate & Causality
# ===========================================================================
def test_couplings_c01_c15_strict_solo_verdict_gate_and_unblocked_defenses():
    t = couplings.SAMPLE_DECISION_TS_MS
    inputs = couplings.build_offline_sample_inputs(t)
    assert len(couplings.COUPLING_CATALOG) == 15

    # 1. Empty solo verdict registry: ZERO couplings graded, ZERO risk-increasing entries allowed,
    #    yet defensive vetoes/blacklists/exits (C04, C08, C11, C14) remain UNBLOCKED!
    empty_reg = couplings.SoloVerdictRegistry()
    gated_empty = couplings.evaluate_all_couplings_c01_c15(inputs, empty_reg, decision_ts_ms=t)
    _assert_no_raw_floats(gated_empty)
    assert couplings.verify_couplings_c01_c15_snapshot(gated_empty) is True
    assert gated_empty["evaluated_count"] == 15
    assert gated_empty["graded_count"] == 0
    assert gated_empty["blocked_awaiting_solo_count"] == 15
    for cid, dec in gated_empty["decisions"].items():
        assert dec["graded"] is False
        assert dec["allowed_entry"] is False
        assert dec["gate_status"] == "BLOCKED_AWAITING_SOLO_VERDICTS"
    # Defensive risk reductions still fire unblocked!
    assert "C04_TWAP_X_FADE_VETO" in gated_empty["active_vetoes"]
    assert "C11_O2_CASCADE_VETO_X_FADE" in gated_empty["active_vetoes"]
    assert gated_empty["decisions"]["C08_M2_INVERSE_FACTORY_BLACKLIST"]["risk_reduction_veto_active"] is True
    assert gated_empty["decisions"]["C14_O1_X_MEME_COLLAPSE_LIQ"]["risk_reduction_veto_active"] is True

    # 2. Future solo verdicts cannot unlock grading (and raise when reject_future_verdicts=True)
    future_reg = couplings.build_complete_solo_verdict_registry(decided_at_ms=t + 60_000)
    gated_future = couplings.evaluate_all_couplings_c01_c15(inputs, future_reg, decision_ts_ms=t)
    assert gated_future["graded_count"] == 0
    with pytest.raises(couplings.CouplingsGateError, match="future solo verdict"):
        couplings.evaluate_all_couplings_c01_c15(inputs, future_reg, decision_ts_ms=t, reject_future_verdicts=True)

    # 3. Complete terminal solo verdict registry: ALL 15 graded cleanly + short-code support ("C01".."C15")
    full_reg = couplings.build_complete_solo_verdict_registry(decided_at_ms=t - 3_600_000)
    short_inputs = {couplings.SPEC_BY_ID[cid].short_code: val for cid, val in inputs.items()}
    gated_full = couplings.evaluate_all_couplings_c01_c15(short_inputs, full_reg, decision_ts_ms=t)
    assert gated_full["graded_count"] == 15
    assert gated_full["blocked_awaiting_solo_count"] == 0
    assert couplings.verify_couplings_c01_c15_snapshot(gated_full) is True
    assert gated_full["decisions"]["C01_SHIELD_X_PERPS"]["allowed_entry"] is True
    assert gated_full["decisions"]["C07_SHIELD_M1_M3_CONFLUENCE"]["effective_size_multiplier"] == "2"

    # 4. C09 refuses American-style options fail-closed; Drift hard-blocked in C14
    bad_c09 = dict(inputs)
    bad_c09["C09_RATE_X_CARRY"] = replace(inputs["C09_RATE_X_CARRY"], exercise_style="AMERICAN")
    with pytest.raises(couplings.CouplingsGateError):
        couplings.evaluate_all_couplings_c01_c15(bad_c09, full_reg, decision_ts_ms=t)

    bad_c14 = dict(inputs)
    bad_c14["C14_O1_X_MEME_COLLAPSE_LIQ"] = replace(inputs["C14_O1_X_MEME_COLLAPSE_LIQ"], listed_on_lending_protocols=("kamino", "drift"))
    with pytest.raises(couplings.CouplingsGateError, match="DRIFT_PROTOCOL_HARD_BLOCKED"):
        couplings.evaluate_all_couplings_c01_c15(bad_c14, full_reg, decision_ts_ms=t)

    # 5. Tampering breaks content_sha256 / snapshot_sha256 seal
    tampered = deepcopy(gated_full)
    tampered["graded_count"] = 14
    assert couplings.verify_couplings_c01_c15_snapshot(tampered) is False


def test_couplings_c01_c15_causality_proof_and_leaky_negative_control():
    proof = couplings.prove_c01_c15_causality()
    assert proof["passed"] is True
    assert proof["causal_prefix_equal"] is True
    assert proof["negative_control_caught"] is True
    assert proof["suffix_perturbed"] is True
    assert proof["prefix_sha256"] == proof["truncated_prefix_sha256"] == proof["perturbed_prefix_sha256"]
    assert proof["prefix_sha256"] != proof["leaky_control_prefix_sha256"]
