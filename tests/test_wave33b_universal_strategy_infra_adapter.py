"""Wave 33-B regression suite (pure Lane A): universal strategy registry & infrastructure adapter.

Covers real-repo discovery and plain-English cataloguing, the nine-upgrade universal wrapper
(exact Decimal math, cost gate, safety vetoes, risk-reduction immunity, fail-closed inputs),
the prefix_sha256 causality proof with its leaky negative control, and the viewer-safe snapshot.
"""
from __future__ import annotations

import ast
import copy
import json
import sys
from dataclasses import replace
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import universal_strategy_infra_adapter as U  # noqa: E402

D = Decimal
NOW = U.SAMPLE_NOW_MS
MODULE_FILE = ROOT / "apex" / "universal_strategy_infra_adapter.py"


@pytest.fixture(scope="module")
def registry() -> list[dict]:
    return U.build_universal_strategy_registry(ROOT)


@pytest.fixture(scope="module")
def by_id(registry) -> dict[str, dict]:
    return {e["strategy_id"]: e for e in registry}


@pytest.fixture(scope="module")
def snapshot() -> dict:
    return U.build_universal_strategy_registry_snapshot(ROOT)


def _tel(**overrides) -> U.InfraTelemetry:
    base = U.InfraTelemetry(
        now_ms=NOW,
        telemetry_ts_ms=NOW - 5_000,
        btc_price=D("96000"),
        btc_ma200=D("90000"),
        r2_box_stress_bp=D("40"),
        bocpd_changepoint_prob=D("0.2"),
        conformal_halfwidth_bps=D("4"),
        vpin=D("0.30"),
        execution_style="ALO_MAKER",
        hl_cancel_priority_rtt_ms=D("18"),
    )
    return replace(base, **overrides)


def _sig(**overrides) -> U.UniversalSignal:
    base = U.UniversalSignal(
        symbol="BTC",
        raw_weight=D("0.40"),
        expected_edge_bps=D("30"),
        price=D("95000"),
        atr_pct=D("0.021"),
        venue="hyperliquid",
        strategy_id="strategies.cross_venue_arb",
        signal_ts_ms=NOW - 1_000,
    )
    return replace(base, **overrides)


def _run(sig=None, tel=None, **kw) -> dict:
    return U.apply_universal_infra_to_signal(sig or _sig(), tel or _tel(), **kw)


# ---------------------------------------------------------------------------
# Constitutional invariants
# ---------------------------------------------------------------------------


def test_constitutional_constants():
    assert U.PAPER_SHADOW_ONLY is True
    assert U.LIVE_ORDER_CAPABLE is False
    assert U.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert U.SCHEMA == "apex.universal_strategy_registry.v1"
    assert U.CONTROL_CENTER_TARGET_VERSION == "21.14.0"
    assert len(U.UPGRADE_FLAGS) == 9 and len(set(U.UPGRADE_FLAGS)) == 9
    assert len(U.MASTER_DESKS) == 10


def test_module_has_no_live_network_or_dynamic_imports():
    tree = ast.parse(MODULE_FILE.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            assert name not in {"__import__", "import_module", "exec_module", "run_path", "run_module", "eval", "exec"}
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in imported)
    assert not imported & {"requests", "urllib.request", "socket", "http.client", "subprocess", "ccxt", "web3", "importlib"}
    assert {m for m in imported if m.startswith("apex")} == {"apex.cross_exchange_edge_loophole_matrix"}


def test_venue_matrix_parity_and_drift_block():
    from apex import cross_exchange_edge_loophole_matrix as M

    assert U.GLOBAL_VENUE_IDS == tuple(M.VENUE_IDS)
    assert len(U.GLOBAL_VENUE_IDS) == 15
    assert not any(M.is_hard_blocked_venue(v) for v in U.GLOBAL_VENUE_IDS)
    assert set(U.VENUE_SLIPPAGE_BP) == set(U.GLOBAL_VENUE_IDS)


def test_closed_family_parity_with_opportunity_radar():
    from apex import unified_opportunity_radar as R

    assert tuple(U.RADAR_CLOSED_FAILED_FAMILIES) == tuple(R.CLOSED_FAILED_FAMILIES)
    assert set(R.CLOSED_FAILED_FAMILIES) <= U.ALL_CLOSED_FAILED_FAMILIES


def test_rust_kernel_registry_matches_wave32c_fleet_list():
    tree = ast.parse((ROOT / "apex" / "app" / "data.py").read_text(encoding="utf-8"))
    tuples: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {"_FLEET_RUST_KERNELS", "_FLEET_SOLANA_AMM_KERNELS", "_FLEET_MULTICHAIN_AMM_KERNELS"}:
                tuples[name] = tuple(ast.literal_eval(node.value))
    fleet = tuples["_FLEET_RUST_KERNELS"] + tuples["_FLEET_SOLANA_AMM_KERNELS"] + tuples["_FLEET_MULTICHAIN_AMM_KERNELS"]
    assert U.RUST_KERNEL_IDS == fleet
    assert len(U.RUST_KERNEL_IDS) == 13
    for kernels in U.VENUE_RUST_KERNELS.values():
        assert set(kernels) <= set(U.RUST_KERNEL_IDS)


# ---------------------------------------------------------------------------
# Real repo discovery & classification
# ---------------------------------------------------------------------------


def test_real_repo_catalogues_every_module(registry):
    discovered = U.discover_strategy_modules(ROOT)
    assert len(discovered) >= 110
    assert len(registry) == len(discovered)
    ids = [e["strategy_id"] for e in registry]
    assert len(ids) == len(set(ids))
    assert {e["module_path"] for e in registry} == {mp for _, mp, _ in discovered}
    for d in U.SCAN_DIRS:
        assert any(e["module_path"].startswith(f"apex/{d}/") for e in registry), d
    summary = U.summarize_registry(registry)
    assert summary["parse_error_count"] == 0
    assert summary["curated_count"] >= 130


def test_every_entry_is_well_formed(registry):
    required = {
        "strategy_id", "module_path", "human_name", "plain_english_summary", "desk", "desk_name",
        "primary_venues", "asset_class", "lifecycle_status", "pod_modes_supported",
        "infra_upgrades_applied", "infra_upgrade_sources", "lane", "catalog_source", "live_order_capable",
    }
    for e in registry:
        assert required <= set(e), e["strategy_id"]
        assert e["module_path"].startswith("apex/") and e["module_path"].endswith(".py")
        assert "__init__" not in e["module_path"]
        summary = e["plain_english_summary"]
        assert summary.strip() and summary.endswith((".", "!", "?")) and len(summary) <= 300, e["strategy_id"]
        assert e["human_name"].strip()
        assert e["desk"] in U.MASTER_DESKS and e["desk_name"] == U.MASTER_DESKS[e["desk"]]
        assert e["primary_venues"] and set(e["primary_venues"]) <= set(U.GLOBAL_VENUE_IDS)
        assert not any("drift" in v for v in e["primary_venues"])
        assert e["asset_class"] in U.VALID_ASSET_CLASSES
        assert e["lifecycle_status"] in U.LIFECYCLE_STATUSES
        assert tuple(e["infra_upgrades_applied"]) == U.UPGRADE_FLAGS
        assert tuple(e["infra_upgrade_sources"]) == U.UPGRADE_FLAGS
        assert e["live_order_capable"] is False


def test_all_active_strategies_have_full_nine_flag_coverage(registry):
    active = [e for e in registry if e["is_active_strategy"]]
    assert len(active) >= 50
    for e in active:
        assert all(v is True for v in e["infra_upgrades_applied"].values()), e["strategy_id"]
        assert set(e["infra_upgrade_sources"].values()) <= {U.SRC_NATIVE, U.SRC_WRAPPER}
        assert e["pod_modes_supported"] == ["STANDALONE", "STACKED_FEDERATED"]
        assert e["wrapper_scope"] in {"FULL_SHADOW_POD", "SHADOW_TWIN_ONLY"}
        native = {f for f, s in e["infra_upgrade_sources"].items() if s == U.SRC_NATIVE}
        assert native == set(e["native_hooks_detected"])
        if e["lifecycle_status"] == U.STATUS_NATIVE:
            assert e["native_hook_count"] >= U.NATIVE_HOOK_MIN_FLAGS
        if e["lifecycle_status"] == U.STATUS_WRAPPER:
            assert e["native_hook_count"] < U.NATIVE_HOOK_MIN_FLAGS
    for e in registry:
        if not e["is_active_strategy"]:
            assert not any(e["infra_upgrades_applied"].values())
            assert set(e["infra_upgrade_sources"].values()) == {U.SRC_NA}
            assert e["pod_modes_supported"] == []
    summary = U.summarize_registry(registry)
    assert summary["all_active_fully_covered"] is True
    for cov in summary["upgrade_coverage"].values():
        assert cov["coverage_pct"] == "100.00" and cov["covered"] == cov["active_total"] == len(active)
        assert cov["native_hook"] + cov["universal_wrapper"] == cov["covered"]
    assert sum(summary["by_status"].values()) == len(registry)
    assert sum(summary["by_desk"].values()) == len(registry)
    assert all(summary["active_by_desk"][d] >= 1 for d in U.DESK_IDS)


def test_lifecycle_status_follows_recorded_verdicts(by_id):
    closed = [
        "strategies.funding_persistence", "strategies.orthogonal_factors", "strategies.carry_maker24",
        "strategies.spot_perp_basis", "strategies.xyz_clientele_tug", "strategies.l1_qp_optimizer",
        "strategies.carry_maker_bounded", "strategies.funding_dispersion_carry", "strategies.low_turnover_blend",
        "strategies.stopgrid", "strategies.stopgrid_study", "gold_sar.engine", "gold_sar.study",
        "strategies.hl_mm.policy", "throne.strategies.momentum_strategy", "throne.strategies.scalping_strategy",
    ]
    for sid in closed:
        assert by_id[sid]["lifecycle_status"] == U.STATUS_CLOSED, sid
        assert by_id[sid]["closed_reason"], sid
    for sid in ("alpha.asia_breakout", "alpha.trend_vt", "alpha.frama_regime", "alpha.fast_hull", "alpha.smc"):
        assert by_id[sid]["lifecycle_status"] == U.STATUS_LIVE_CORE
        assert by_id[sid]["lane"] == U.LANE_LIVE_REACHABLE
        assert by_id[sid]["wrapper_scope"] == "SHADOW_TWIN_ONLY"
    assert by_id["carry_exec.engine"]["lifecycle_status"] == U.STATUS_LIVE_CORE
    assert all(e["lane"] == U.LANE_B for sid, e in by_id.items() if sid.startswith("carry_exec."))
    for sid in ("strategies.run_studies", "gold_sar.ticks", "throne.indicators", "micro.recorder", "alpha.base"):
        assert by_id[sid]["lifecycle_status"] == U.STATUS_HELPER
        assert by_id[sid]["helper_role"]
    for sid in ("rates.usd_rate_map", "liq_desk.cascade_and_radar", "ground_truth.thermal_and_onchain"):
        assert by_id[sid]["lifecycle_status"] == U.STATUS_PAPER_SLEEVE
    assert by_id["strategies.mt5_macro_fx_commodities_engine"]["primary_venues"] == ["icmarkets_mt5_demo"]


def test_registry_scan_never_imports_scanned_modules():
    before = {m for m in sys.modules if m.startswith(("apex.strategies.", "apex.carry_exec.", "apex.gold_sar.", "apex.throne."))}
    U._FACTS_CACHE.clear()
    U.build_universal_strategy_registry(ROOT)
    after = {m for m in sys.modules if m.startswith(("apex.strategies.", "apex.carry_exec.", "apex.gold_sar.", "apex.throne."))}
    assert after == before


def test_synthetic_repo_heuristics_sanitize_and_never_execute(tmp_path):
    strat = tmp_path / "apex" / "strategies"
    strat.mkdir(parents=True)
    (strat / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "EXECUTED"
    (strat / "new_funding_edge.py").write_text(
        '"""Collects funding from crowded longs, see https://example.org/x and 0x'
        + "ab" * 20
        + ' for details."""\n'
        f"open({str(marker)!r}, 'w').write('x')\n"
        "def signal(x):\n    return x\n",
        encoding="utf-8",
    )
    (strat / "broken_alpha.py").write_text("def oops(:\n", encoding="utf-8")
    (strat / "cache_data.py").write_text('"""Loads files."""\ndef load():\n    return 1\n', encoding="utf-8")
    sub = strat / "pkg"
    sub.mkdir()
    (sub / "inner_engine.py").write_text('"""Nested engine trades basis."""\ndef run():\n    return 0\n', encoding="utf-8")
    (strat / "huge.py").write_bytes(b"#" * (U._MAX_SOURCE_BYTES + 1))

    entries = {e["strategy_id"]: e for e in U.build_universal_strategy_registry(tmp_path)}
    assert not marker.exists()
    assert "strategies.huge" not in entries
    new = entries["strategies.new_funding_edge"]
    assert new["catalog_source"] == "AST_HEURISTIC"
    assert new["desk"] == U.DESK_CARRY
    assert new["lifecycle_status"] == U.STATUS_WRAPPER
    assert "http" not in new["plain_english_summary"] and "0x" not in new["plain_english_summary"]
    assert entries["strategies.broken_alpha"]["parse_ok"] is False
    assert entries["strategies.broken_alpha"]["lifecycle_status"] == U.STATUS_HELPER
    assert entries["strategies.cache_data"]["lifecycle_status"] == U.STATUS_HELPER
    assert entries["strategies.pkg.inner_engine"]["module_path"] == "apex/strategies/pkg/inner_engine.py"
    flat = {e["strategy_id"] for e in U.build_universal_strategy_registry(tmp_path, include_subpackages=False)}
    assert "strategies.pkg.inner_engine" not in flat
    snap = U.build_universal_strategy_registry_snapshot(tmp_path, include_proof=False)
    assert U.verify_registry_snapshot(snap)
    assert str(tmp_path) not in json.dumps(snap)


# ---------------------------------------------------------------------------
# Universal wrapper: the nine upgrades
# ---------------------------------------------------------------------------


def test_legacy_tuple_passes_all_nine_upgrades_with_exact_decimal_math():
    legacy = ("BTC", "0.40", "30", "95000", "0.021", "hyperliquid")
    t = U.apply_universal_infra_to_signal(legacy, _tel(), strategy_id="strategies.cross_venue_arb")
    assert t["decision"] == U.DECISION_APPROVED
    assert t["all_upgrades_applied"] is True
    assert set(t["upgrade_stages"]) == set(U.UPGRADE_FLAGS)
    assert set(t["upgrade_stages"].values()) == {U.STAGE_APPLIED}
    # 1. 4x ATR(20) stop: 4 x 0.021 = 0.084 -> long stop at 95000 x 0.916
    assert t["stop"]["stop_distance_pct"] == "0.08400000"
    assert t["stop"]["stop_price_reference"] == "87020.00000000"
    # 2. regime: BTC above MA200, box stress 40 bp -> 1.00
    assert t["regime"]["regime_code"] == "REGIME_NORMAL" and t["regime"]["regime_multiplier"] == "1.00000000"
    # 4. ALO maker cost: 1.5 + 0.30 x 4.0 adverse selection = 2.7 one way, 5.4 round trip
    assert t["cost"]["execution_path"] == "ALO_MAKER"
    assert t["cost"]["round_trip_cost_bps"] == "5.4000" and t["cost"]["net_edge_bps"] == "24.6000"
    # 3. BOCPD (1 - 0.85 x 0.2) x conformal 24.6 / (24.6 + 4)
    combined = (D(1) - D("0.85") * D("0.2")) * (D("24.6") / (D("24.6") + D(4)))
    assert t["sizing"]["combined_multiplier"] == format(combined.quantize(D("1e-8")), "f")
    expected = (D("0.40") * D(t["sizing"]["combined_multiplier"])).quantize(D("1e-8"), rounding=ROUND_DOWN)
    assert t["final_target_weight"] == format(expected, "f")
    assert D(t["final_target_weight"]) < D("0.40")
    # 6. standalone ticket, 7. 15-venue router, 8. HL ALO rust kernel
    assert t["center_book"]["crossing_tag"] == "STANDALONE_ISOLATED_TICKET"
    assert t["venue_status"] == "LIVE_PUBLIC_READY"
    assert t["rust_kernel_ids"] == ["hl_alo"]
    assert t["paper_shadow_only"] is True and t["live_order_capable"] is False
    assert t["ticket_id"].startswith("u33b-") and len(t["ticket_id"]) == 37
    assert json.loads(json.dumps(t, allow_nan=False)) == t
    assert t == U.apply_universal_infra_to_signal(legacy, _tel(), strategy_id="strategies.cross_venue_arb")


def test_atr_stop_clamps_and_short_side():
    assert U.compute_atr4x_stop("100", "0.001", 1)["stop_distance_pct"] == "0.05000000"
    assert U.compute_atr4x_stop("100", "0.5", 1)["stop_distance_pct"] == "0.60000000"
    short = U.compute_atr4x_stop("100", "0.02", -1)
    assert short["stop_price_reference"] == "108.00000000"
    with pytest.raises(U.UniversalAdapterError):
        U.compute_atr4x_stop("0", "0.02", 1)


@pytest.mark.parametrize(
    "btc,ma,box,mult,code",
    [
        ("96000", "90000", "40", "1.00", "REGIME_NORMAL"),
        ("96000", "90000", "99.99", "1.00", "REGIME_NORMAL"),
        ("85000", "90000", "40", "0.50", "REGIME_STRESS_BTC_BELOW_MA200"),
        ("96000", "90000", "100", "0.50", "REGIME_STRESS_BOX_STRESS_100BP"),
        ("85000", "90000", "100", "0.25", "REGIME_CRISIS_BTC_BELOW_MA200_AND_BOX_100BP"),
        ("96000", "90000", "130", "0.25", "REGIME_CRISIS_BOX_STRESS_130BP"),
    ],
)
def test_regime_throttle_levels(btc, ma, box, mult, code):
    got_mult, got_code = U.compute_regime_throttle(btc, ma, box)
    assert got_mult == D(mult) and got_code == code


def test_bocpd_conformal_multiplier_bounds():
    full = U.compute_bocpd_conformal_multiplier("0", "0", "20")
    assert full["combined_multiplier"] == "1.00000000"
    floor = U.compute_bocpd_conformal_multiplier("1", "1000", "5")
    assert floor["combined_multiplier"] == "0.15000000"
    for p in ("0", "0.3", "0.7", "1"):
        for w in ("0", "3", "50"):
            m = D(U.compute_bocpd_conformal_multiplier(p, w, "12")["combined_multiplier"])
            assert D("0.15") <= m <= D("1.00")


def test_cost_gate_alo_fallbacks_and_hip3_growth_mode():
    slow = U.compute_execution_cost_gate(venue="hyperliquid", symbol="BTC", expected_edge_bps="30",
                                         execution_style="ALO_MAKER", vpin="0.3", hl_cancel_priority_rtt_ms="55")
    assert slow["execution_path"] == "TAKER" and "HL_CANCEL_PRIORITY_RTT_ABOVE_40MS_TAKER_COST" in slow["cost_notes"]
    assert slow["round_trip_cost_bps"] == "13.0000"  # (4.5 taker + 2.0 slippage) x 2
    missing = U.compute_execution_cost_gate(venue="hyperliquid", symbol="BTC", expected_edge_bps="30",
                                            execution_style="ALO_MAKER", vpin="0.3")
    assert missing["execution_path"] == "TAKER"
    toxic = U.compute_execution_cost_gate(venue="binance", symbol="DOGEUSDT", expected_edge_bps="30",
                                          execution_style="ALO_MAKER", vpin="0.85")
    assert toxic["execution_path"] == "TAKER" and "VPIN_TOXIC_MAKER_UNSAFE_TAKER_COST" in toxic["cost_notes"]
    growth = U.compute_execution_cost_gate(venue="hyperliquid", symbol="xyz:NVDA", expected_edge_bps="10",
                                           execution_style="ALO_MAKER", vpin="0", hl_cancel_priority_rtt_ms="10",
                                           hip3_growth_mode=True)
    assert growth["maker_fee_bps"] == "0.3000" and growth["taker_fee_bps"] == "0.9000"
    assert growth["round_trip_cost_bps"] == "0.6000"
    standard = U.compute_execution_cost_gate(venue="hyperliquid", symbol="xyz:GOLD", expected_edge_bps="10",
                                             execution_style="TAKER", vpin="0")
    assert standard["taker_fee_bps"] == "9.0000" and standard["round_trip_cost_bps"] == "30.0000"
    assert standard["viable"] is False


def test_negative_net_of_cost_opening_is_refused():
    t = _run(_sig(expected_edge_bps=D("5")))
    assert t["decision"] == U.DECISION_BELOW_COST
    assert t["reject_codes"] == ["NEGATIVE_NET_OF_COST"]
    assert t["final_target_weight"] == "0" and t["delta_weight"] == "0"
    added = _run(_sig(expected_edge_bps=D("5.4"), current_weight=D("0.2"), raw_weight=D("0.6")))
    assert added["decision"] == U.DECISION_BELOW_COST and added["final_target_weight"] == "0.20000000"


@pytest.mark.parametrize(
    "sig_kw,tel_kw,code",
    [
        ({}, {"o4_manipulation_alert": True}, "O4_MANIPULATION_SELF_DEFENCE_NO_HOLD"),
        ({"venue": "drift_v2"}, {}, "DRIFT_HARD_BLOCKED"),
        ({"venue": "Drift"}, {}, "DRIFT_HARD_BLOCKED"),
        ({"venue": "solana_defi_jito", "symbol": "SOL"}, {"flash_loan_provider": "kamino", "flash_fee_bp": D("0")},
         "KAMINO_ZERO_BP_FLASH_FEE_REFUSED"),
        ({"venue": "solana_defi_jito", "symbol": "SOL"}, {"flash_loan_provider": "klend"}, "KAMINO_ZERO_BP_FLASH_FEE_REFUSED"),
        ({"venue": "ethereum_l2_evm", "symbol": "ETH"}, {"flash_loan_provider": "aave_v3", "flash_fee_bp": D("0")},
         "UNVERIFIED_ZERO_BP_FLASH_FEE_REFUSED"),
        ({"venue": "solana_defi_jito", "symbol": "SOL"}, {"flash_loan_provider": "drift"}, "DRIFT_HARD_BLOCKED"),
        ({"venue": "icmarkets_mt5_demo", "symbol": "XAUUSD"}, {}, "MT5_LIVE_HARD_BLOCKED"),
        ({"venue": "icmarkets_mt5_demo", "symbol": "XAUUSD"}, {"mt5_account_mode": "LIVE"}, "MT5_LIVE_HARD_BLOCKED"),
        ({"venue": "mt5_live"}, {"mt5_account_mode": "DEMO"}, "MT5_LIVE_HARD_BLOCKED"),
        ({"strategy_id": "strategies.carry_maker24"}, {}, "CLOSED_FAILED_FAMILY_BLOCKED"),
        ({"strategy_id": "gold_sar.engine"}, {}, "CLOSED_FAILED_FAMILY_BLOCKED"),
        ({"family": "stopgrid"}, {}, "CLOSED_FAILED_FAMILY_BLOCKED"),
        ({"family": "hour_season"}, {}, "CLOSED_FAILED_FAMILY_BLOCKED"),
        ({"tactic_tags": ("spoofing",)}, {}, "HARD_LINE_1_FORBIDDEN_TACTIC"),
    ],
)
def test_safety_vetoes_block_openings(sig_kw, tel_kw, code):
    t = _run(_sig(**sig_kw), _tel(**tel_kw))
    assert t["decision"] == U.DECISION_VETO, t["reject_codes"]
    assert code in t["reject_codes"]
    assert t["upgrade_stages"][U.UPG_VETO] == U.STAGE_VETOED
    assert t["final_target_weight"] == "0"


def test_verified_venues_and_lenders_pass_the_veto_bus():
    mt5 = _run(_sig(venue="icmarkets_mt5_demo", symbol="XAUUSD", expected_edge_bps=D("12")),
               _tel(mt5_account_mode="DEMO", execution_style="TAKER"))
    assert mt5["decision"] == U.DECISION_APPROVED, mt5["reject_codes"]
    morpho = _run(_sig(venue="ethereum_l2_evm", symbol="ETH", expected_edge_bps=D("40")),
                  _tel(flash_loan_provider="morpho_blue", flash_fee_bp=D("0")))
    assert morpho["decision"] == U.DECISION_APPROVED
    paid = _run(_sig(venue="solana_defi_jito", symbol="SOL", expected_edge_bps=D("40")),
                _tel(flash_loan_provider="kamino", flash_fee_bp=D("1")))
    assert paid["decision"] == U.DECISION_APPROVED and paid["cost"]["flash_fee_bps"] == "1.0000"
    assert paid["rust_kernel_ids"][0] == "jito_ev"


def test_unknown_venue_fails_closed():
    t = _run(_sig(venue="some_new_dex"))
    assert t["decision"] == U.DECISION_FAIL_CLOSED
    assert "FAIL_CLOSED_UNKNOWN_VENUE_NOT_IN_15_VENUE_MATRIX" in t["reject_codes"]


# ---------------------------------------------------------------------------
# Unconditional risk-reduction immunity
# ---------------------------------------------------------------------------

_HOSTILE_TEL = dict(
    telemetry_ts_ms=NOW - 10_000_000,  # stale
    btc_price=float("nan"),
    bocpd_changepoint_prob=True,
    vpin=D("Infinity"),
    o4_manipulation_alert=True,
)


def test_reduce_only_passes_unattenuated_through_hostile_inputs():
    sig = _sig(raw_weight=D("0.10"), current_weight=D("0.40"), reduce_only=True, venue="drift_v2",
               price=float("nan"), atr_pct=True, expected_edge_bps=D("-50"), strategy_id="strategies.carry_maker24")
    t = _run(sig, _tel(**_HOSTILE_TEL))
    assert t["decision"] == U.DECISION_IMMUNE
    assert t["final_target_weight"] == "0.10000000" and t["delta_weight"] == "-0.30000000"
    assert t["risk_adding"] is False and t["reject_codes"] == []
    assert t["upgrade_stages"][U.UPG_VETO] == U.STAGE_BYPASSED


@pytest.mark.parametrize("action", ["HALT", "REDUCE_ONLY"])
def test_halt_and_reduce_only_clamp_to_pure_reductions(action):
    cut = _run(_sig(action=action, raw_weight=D("-0.25"), current_weight=D("-0.75")), _tel(**_HOSTILE_TEL))
    assert cut["decision"] == U.DECISION_IMMUNE and cut["final_target_weight"] == "-0.25000000"
    grow = _run(_sig(action=action, raw_weight=D("0.90"), current_weight=D("0.50")), _tel(**_HOSTILE_TEL))
    assert grow["decision"] == U.DECISION_HOLD and grow["final_target_weight"] == "0.50000000"
    flip = _run(_sig(action=action, raw_weight=D("-0.50"), current_weight=D("0.50")), _tel(**_HOSTILE_TEL))
    assert flip["final_target_weight"] == "0"


def test_flatten_always_goes_to_zero():
    t = U.apply_universal_infra_to_signal(
        _sig(action="FLATTEN", raw_weight=float("nan"), current_weight=D("-2.5"), venue="drift"), None
    )
    assert t["decision"] == U.DECISION_IMMUNE and t["final_target_weight"] == "0"
    assert t["delta_weight"] == "2.50000000"


def test_purely_reducing_target_under_normal_action_skips_every_gate():
    t = _run(_sig(raw_weight=D("0.20"), current_weight=D("0.60")), _tel(**_HOSTILE_TEL))
    assert t["decision"] == U.DECISION_IMMUNE and t["final_target_weight"] == "0.20000000"
    vetoed_flip = _run(_sig(raw_weight=D("-0.50"), current_weight=D("0.50")), _tel(o4_manipulation_alert=True))
    assert vetoed_flip["decision"] == U.DECISION_VETO and vetoed_flip["final_target_weight"] == "0"


def test_reduction_with_unreadable_inputs_never_adds_risk():
    held = _run(_sig(reduce_only=True, raw_weight=float("nan"), current_weight=D("0.30")))
    assert held["decision"] == U.DECISION_HOLD and held["final_target_weight"] == "0.30000000"
    unknown = _run(_sig(reduce_only=True, raw_weight=D("0.1"), current_weight=float("inf")))
    assert unknown["decision"] == U.DECISION_HOLD and unknown["final_target_weight"] is None
    close = _run(_sig(reduce_only=True, raw_weight=D("0"), current_weight="garbage"))
    assert close["decision"] == U.DECISION_IMMUNE and close["final_target_weight"] == "0"


# ---------------------------------------------------------------------------
# Fail closed on bad telemetry and inputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sig_kw,tel_kw,code",
    [
        ({"raw_weight": D("NaN")}, {}, "FAIL_CLOSED_NON_FINITE_RAW_WEIGHT"),
        ({"raw_weight": 0.4}, {}, "FAIL_CLOSED_FLOAT_FORBIDDEN_RAW_WEIGHT"),
        ({"raw_weight": True}, {}, "FAIL_CLOSED_BOOL_NOT_NUMBER_RAW_WEIGHT"),
        ({"raw_weight": D("11")}, {}, "FAIL_CLOSED_ABOVE_MAXIMUM_RAW_WEIGHT"),
        ({"price": float("inf")}, {}, "FAIL_CLOSED_FLOAT_FORBIDDEN"),
        ({"price": D("sNaN")}, {}, "FAIL_CLOSED_NON_FINITE"),
        ({"atr_pct": True}, {}, "FAIL_CLOSED_BOOL_NOT_NUMBER"),
        ({"expected_edge_bps": None}, {}, "FAIL_CLOSED_MISSING_VALUE"),
        ({}, {"telemetry_ts_ms": NOW - 400_000}, "FAIL_CLOSED_STALE_TELEMETRY"),
        ({}, {"telemetry_ts_ms": NOW + 1}, "FAIL_CLOSED_FUTURE_TELEMETRY"),
        ({"signal_ts_ms": NOW + 5}, {}, "FAIL_CLOSED_FUTURE_SIGNAL"),
        ({"signal_ts_ms": NOW - 900_000}, {}, "FAIL_CLOSED_STALE_SIGNAL"),
        ({}, {"btc_price": D("Infinity")}, "FAIL_CLOSED_NON_FINITE"),
        ({}, {"btc_ma200": True}, "FAIL_CLOSED_BOOL_NOT_NUMBER"),
        ({}, {"r2_box_stress_bp": None}, "FAIL_CLOSED_MISSING_VALUE"),
        ({}, {"bocpd_changepoint_prob": D("1.5")}, "FAIL_CLOSED_ABOVE_MAXIMUM"),
        ({}, {"vpin": 0.3}, "FAIL_CLOSED_FLOAT_FORBIDDEN"),
        ({}, {"hip3_growth_mode": "yes"}, "FAIL_CLOSED_INVALID_BOOL"),
        ({}, {"o4_manipulation_alert": 0}, "FAIL_CLOSED_INVALID_BOOL"),
        ({}, {"now_ms": True}, "FAIL_CLOSED_INVALID_INT"),
        ({"action": "YOLO"}, {}, "FAIL_CLOSED_INVALID_ACTION"),
        ({"reduce_only": "no"}, {}, "FAIL_CLOSED_INVALID_REDUCE_ONLY_FLAG"),
        ({"symbol": ""}, {}, "FAIL_CLOSED_INVALID_SYMBOL"),
    ],
)
def test_risk_adding_requests_fail_closed(sig_kw, tel_kw, code):
    t = _run(_sig(**sig_kw), _tel(**tel_kw))
    assert t["decision"] == U.DECISION_FAIL_CLOSED, t["reject_codes"]
    assert code in t["reject_codes"]
    assert t["final_target_weight"] in ("0", None)
    assert t["all_upgrades_applied"] is False
    json.dumps(t, allow_nan=False)


def test_unreadable_telemetry_container_fails_closed_for_openings_only():
    opening = U.apply_universal_infra_to_signal(_sig(), {"now_ms": NOW, "bogus": 1})
    assert opening["decision"] == U.DECISION_FAIL_CLOSED
    assert "FAIL_CLOSED_UNKNOWN_TELEMETRY_FIELD" in opening["reject_codes"]
    closing = U.apply_universal_infra_to_signal(_sig(raw_weight=D("0"), current_weight=D("0.3")), "not telemetry")
    assert closing["decision"] == U.DECISION_IMMUNE and closing["final_target_weight"] == "0"


def test_signal_container_validation():
    with pytest.raises(U.UniversalAdapterError):
        U.coerce_signal(("BTC", "0.1"))
    with pytest.raises(U.UniversalAdapterError):
        U.coerce_signal({"symbol": "BTC", "raw_weight": "0.1"})
    with pytest.raises(U.UniversalAdapterError):
        U.coerce_signal({**{f: "1" for f in U._SIGNAL_FIELDS}, "api_key": "x"})
    with pytest.raises(U.UniversalAdapterError):
        _run(pod_mode="LIVE")


# ---------------------------------------------------------------------------
# Pod wrapper
# ---------------------------------------------------------------------------


def test_pod_wrapper_refuses_live_and_helpers(by_id):
    with pytest.raises(U.UniversalAdapterError) as exc:
        U.UpgradedStrategyPodWrapper("strategies.cross_venue_arb", live=True)
    assert exc.value.code == "LIVE_FORBIDDEN"
    with pytest.raises(U.UniversalAdapterError) as exc:
        U.UpgradedStrategyPodWrapper("micro.recorder", registry_entry=by_id["micro.recorder"])
    assert exc.value.code == "SUPPORT_HELPER_NOT_A_STRATEGY"
    with pytest.raises(U.UniversalAdapterError):
        U.UpgradedStrategyPodWrapper("strategies.cross_venue_arb", registry_entry=by_id["micro.mm"])


def test_pod_wrapper_tracks_its_paper_book_and_blocks_closed_openings(by_id):
    pod = U.UpgradedStrategyPodWrapper("strategies.twap_metaorder", registry_entry=by_id["strategies.twap_metaorder"])
    first = pod.process_one(("ETH", "0.50", "40", "3500", "0.03", "hyperliquid"), _tel())
    assert first["decision"] == U.DECISION_APPROVED
    held = D(first["final_target_weight"])
    assert pod.positions == {"ETH": format(held, "f")}
    second = pod.process_one(("ETH", "0.10", "40", "3500", "0.03", "hyperliquid"), _tel(o4_manipulation_alert=True))
    assert second["decision"] == U.DECISION_IMMUNE and second["current_weight"] == format(held, "f")
    assert pod.positions == {"ETH": "0.10000000"}
    closed = U.UpgradedStrategyPodWrapper("gold_sar.engine", registry_entry=by_id["gold_sar.engine"])
    blocked = closed.process_one(("XAUUSD", "0.5", "50", "2400", "0.01", "icmarkets_mt5_demo"), _tel(mt5_account_mode="DEMO"))
    assert blocked["decision"] == U.DECISION_VETO and "CLOSED_FAILED_FAMILY_BLOCKED" in blocked["reject_codes"]


def test_stacked_federated_center_book_crossing_and_batch_seal(by_id):
    pod = U.UpgradedStrategyPodWrapper("strategies.cross_venue_arb", pod_mode="STACKED_FEDERATED")
    tel = _tel(center_book_opposite_weights={"BTC": D("-0.05"), "SOL": D("-1")})
    batch = pod.process([
        ("BTC", "0.40", "30", "95000", "0.021", "hyperliquid"),
        ("SOL", "0.20", "30", "180", "0.04", "hyperliquid"),
        ("ETH", "0.20", "30", "3500", "0.03", "hyperliquid"),
    ], tel)
    btc, sol, eth = batch["tickets"]
    assert btc["center_book"]["crossing_tag"] == "CENTER_BOOK_CROSSED"
    assert btc["center_book"]["internal_crossed_weight"] == "0.05000000"
    assert D(btc["center_book"]["external_residual_weight"]) == D(btc["delta_weight"]) - D("0.05")
    assert sol["center_book"]["crossing_tag"] == "CENTER_BOOK_FULLY_CROSSED"
    assert sol["center_book"]["external_residual_weight"] == "0E-8" or D(sol["center_book"]["external_residual_weight"]) == 0
    assert eth["center_book"]["crossing_tag"] == "CENTER_BOOK_NO_PEER_FLOW"
    assert batch["decision_counts"] == {U.DECISION_APPROVED: 3}
    assert len(batch["batch_sha256"]) == 64 and batch["live_order_capable"] is False
    again = U.UpgradedStrategyPodWrapper("strategies.cross_venue_arb", pod_mode="STACKED_FEDERATED").process(
        [("BTC", "0.40", "30", "95000", "0.021", "hyperliquid"), ("SOL", "0.20", "30", "180", "0.04", "hyperliquid"),
         ("ETH", "0.20", "30", "3500", "0.03", "hyperliquid")], tel)
    assert again["batch_sha256"] == batch["batch_sha256"]


# ---------------------------------------------------------------------------
# Causality proof
# ---------------------------------------------------------------------------


def test_prefix_sha256_causality_proof_with_leaky_negative_control():
    proof = U.prove_universal_adapter_causality()
    assert proof["causal_invariant_holds"] is True
    assert proof["prefix_identical"] is True and proof["full_changed"] is True
    assert proof["negative_control_detects_lookahead"] is True
    assert proof["proof_has_power"] is True
    assert proof["leaky_prefix_base_sha256"] != proof["leaky_prefix_mutated_sha256"]
    for cut in (1, 4, 9):
        assert U.prove_universal_adapter_causality(cutoff_index=cut, pod_mode="STANDALONE")["causal_invariant_holds"]
    assert U.prove_universal_adapter_causality() == proof


def test_causality_proof_input_validation():
    frames = U.build_sample_causality_frames(4)
    with pytest.raises(U.UniversalAdapterError):
        U.prove_universal_adapter_causality(frames[:2])
    reordered = [frames[1], frames[0], frames[2], frames[3]]
    with pytest.raises(U.UniversalAdapterError) as exc:
        U.prove_universal_adapter_causality(reordered, cutoff_index=1)
    assert exc.value.code == "NON_MONOTONIC_FRAMES"


# ---------------------------------------------------------------------------
# Viewer-safe sealed snapshot
# ---------------------------------------------------------------------------


def test_snapshot_is_sealed_viewer_safe_and_deterministic(snapshot):
    assert snapshot["schema"] == "apex.universal_strategy_registry.v1"
    assert snapshot["control_center_target_version"] == "21.14.0"
    assert snapshot["paper_shadow_only"] is True and snapshot["live_order_capable"] is False
    assert U.verify_registry_snapshot(snapshot) is True
    assert U.find_viewer_safety_violations(snapshot) == []
    assert snapshot["summary"]["all_active_fully_covered"] is True
    assert snapshot["summary"]["total_modules"] == len(snapshot["strategies"]) >= 110
    assert snapshot["causality_proof"]["causal_invariant_holds"] is True
    assert [t["decision"] for t in snapshot["wrapper_demo_tickets"]] == [
        U.DECISION_APPROVED, U.DECISION_BELOW_COST, U.DECISION_IMMUNE,
    ]
    text = json.dumps(snapshot, allow_nan=False)
    for needle in (str(ROOT), "http://", "https://", "Users", "AppData", "\\\\"):
        assert needle not in text
    assert U.build_universal_strategy_registry_snapshot(ROOT)["snapshot_sha256"] == snapshot["snapshot_sha256"]


def test_snapshot_tamper_and_injection_detection(snapshot):
    tampered = copy.deepcopy(snapshot)
    closed = next(e for e in tampered["strategies"] if e["lifecycle_status"] == U.STATUS_CLOSED)
    closed["lifecycle_status"] = U.STATUS_WRAPPER  # quietly reopen an archived strategy
    assert U.verify_registry_snapshot(tampered) is False
    relabeled = copy.deepcopy(snapshot)
    relabeled["summary"]["all_active_fully_covered"] = False
    assert U.verify_registry_snapshot(relabeled) is False
    floaty = copy.deepcopy(snapshot)
    floaty["summary"]["total_modules"] = 1.5
    assert U.verify_registry_snapshot(floaty) is False
    assert U.verify_registry_snapshot({"snapshot_sha256": "0" * 64}) is False
    assert U.verify_registry_snapshot("nope") is False
    bad = {
        "url": "see https://example.org",
        "wallet": "0x" + "ab" * 20,
        "path": "C:\\Users\\someone\\keys",
        "api_key": "x",
        "hash": "f" * 64,
        "sol": "So1anaAddre55WithMixedCase123456789abcdXY",  # base58 alphabet: no 0, O, I or l
    }
    codes = {v.split(":")[0] for v in U.find_viewer_safety_violations(bad)}
    assert {"RAW_URL", "RAW_EVM_ADDRESS", "HOST_PATH", "FORBIDDEN_KEY", "UNLABELED_HEX64", "RAW_BASE58_ADDRESS"} <= codes
    assert U.find_viewer_safety_violations({"ticket_id": "u33b-" + "abcdef12" * 4, "x_sha256": "f" * 64}) == []


def test_cli_prints_summary(capsys):
    assert U.main([]) == 0
    out = capsys.readouterr().out
    assert "apex.universal_strategy_registry.v1" in out and "fully covered: True" in out
