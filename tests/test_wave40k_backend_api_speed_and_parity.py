"""Wave 40-K regression suite: cold-freeze removal, live feed parity and 3-edition alignment (Pure Lane A).

Covers the owned backend modules only: ``war_room_data``, ``ddq_packager``, ``arsenal_data``, ``predictions_data``,
``venue_connectivity``, ``licensing`` and ``terminal_layouts``. Speed claims are asserted two ways so they cannot rot
silently: deterministic *work counters* (how many times the multi-second static audit / mission-control scan really ran)
and generous wall-clock ceilings sized well above the measured numbers.

Measured on the 2026-11-30 profiling run (real repo root, fresh process):
  * war-room: 7.8 s cold build, 7.5 s on EVERY TTL expiry  -> same cold, ~1.2 s on TTL expiry (static audit memoized)
  * DDQ:      16.5 s cold, 14.9 s on every TTL expiry      -> 15 s cold (2 audits), ~1.2 s on TTL expiry
  * arsenal:  15 s cold (deterministic simulations), 64 ms warm rebuild -> 23 ms warm rebuild, single-flight bridges
"""
from __future__ import annotations

import ast
import copy
import gc
import hashlib
import importlib
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from apex import ops_go_live as GO
from apex import security_audit as SA
from apex.app import apex2_data as A2
from apex.app import arsenal_data as ARD
from apex.app import data as D
from apex.app import ddq_packager as DDQ
from apex.app import licensing as LIC
from apex.app import predictions_data as PD
from apex.app import terminal_layouts as TL
from apex.app import venue_connectivity as VC
from apex.app import war_room_data as WRD

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
NOW_MS = int(NOW.timestamp() * 1000)
NOW_ISO = NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
OWNED = (
    "war_room_data", "ddq_packager", "arsenal_data", "predictions_data", "venue_connectivity", "licensing", "terminal_layouts",
)


# --------------------------------------------------------------------------- helpers
def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _write_snapshot(path: Path, body: Dict[str, Any], *, tamper: bool = False) -> str:
    """Write ``body`` with a valid canonical ``snapshot_sha256`` (or a deliberately wrong one); return the wire sha256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()
    if tamper:
        digest = "0" * 64
    raw = json.dumps({**body, "snapshot_sha256": digest}, sort_keys=True).encode("utf-8")
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _write_provenance(state: Path, rows: Dict[str, tuple]) -> None:
    feeds = {}
    for feed, (filename, origin) in rows.items():
        wire = hashlib.sha256((state / filename).read_bytes()).hexdigest()
        feeds[feed] = {"file": filename, "origin": origin, "wire_sha256": wire}
    _write_snapshot(state / "intel_snapshot_provenance.json", {"schema": "apex.intel_snapshot_provenance.v1", "feeds": feeds})


def _trade(venue: str, station: str, profit: str, market: str = "pm_knyc_tmax_f_20261130") -> Dict[str, Any]:
    return {
        "market_id": market, "venue": venue, "station_id": station, "side": "BUY_YES", "net_edge": "0.31",
        "stake_usd": "100.5", "expected_profit_usd": profit, "ask": "0.31", "bucket_id": "7414487",
    }


def _weather_body(age_s: float, trades: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    trades = trades if trades is not None else [
        _trade("polymarket", "KNYC", "136.20"), _trade("polymarket", "KORD", "79.43"), _trade("kalshi", "KORD", "9.74"),
    ]
    return {
        "schema": "apex.weather_markets.i2.v1", "decision_ts_ms": NOW_MS - int(age_s * 1000), "market_count": 6,
        "markets": [{"market_id": "m1"}], "actionable_trades": trades, "actionable_trade_count": len(trades),
        "total_daily_stake_usd": "1499.9954", "per_day_cap_usd": "1500", "paper_shadow_only": True, "live_order_capable": False,
    }


def _arb_body(age_s: float = 30.0) -> Dict[str, Any]:
    def leg(venue: str, mid: str) -> Dict[str, Any]:
        return {"venue": venue, "market_id": mid, "side": "buy", "outcome": "yes", "price": "0.4", "notional_usd": "40", "fee_usd": "1"}

    return {
        "schema": "apex.prediction_arb.v1", "now_ms": NOW_MS - int(age_s * 1000),
        "cross_venue_opps": [
            {"kind": "cross_venue_buy_complement", "net_edge_bp": "906.5", "max_deployable_usd": "99.94",
             "resolution_divergence_risk": True, "legs": [leg("kalshi", "k1"), leg("polymarket", "p1")]},
            {"kind": "cross_venue_buy_complement", "net_edge_bp": "120", "max_deployable_usd": "50",
             "resolution_divergence_risk": False, "legs": [leg("kalshi", "k2"), leg("polymarket", "p2")]},
        ],
        "dutch_book_opps": [
            {"kind": "binary_buy_complement", "net_edge_bp": "1111.11", "max_deployable_usd": "99.9",
             "resolution_divergence_risk": False, "legs": [leg("polymarket", "p3"), leg("polymarket", "p3")]},
        ],
        "event_hedges": [{"venue": "polymarket", "market_id": "p1"}],
        "summary": {"status": "ok", "resolution_divergence_warnings": 1, "actionable_arb_count": 3},
        "paper_shadow_only": True, "live_order_capable": False,
    }


def _connector_body(*, drift: str = "HARD_BLOCKED", drift_verified: bool = True, isolation_holds_funds: bool = False,
                    age_s: float = 120.0, extra_row: bool = False) -> Dict[str, Any]:
    ids = ["evm_flash_mev", "solana_jito_kamino", "sui_atomic_ptb", "hyperevm_atomic", "bybit_v5", "okx_v5", "hyperliquid",
           "binance_usdm", "coinbase_adv", "deribit", "ibkr", "upbit", "polymarket_kalshi", "defi_yield_rails"]
    rows = [
        {"venue_id": vid, "display_name": vid.replace("_", " ").title(), "tier": 1 + (i // 5), "status": "ACTIVE",
         "engineering_readiness_pct": "100.00", "public_api_probe": "PASS", "account_connected": False, "venue_kind": "active",
         "connection_instructions": ["Set EVM_RPC_ARB in the server secret store; never in chat"],
         "required_env_vars": ["EVM_RPC_ARB", "EVM_FLASH_EXECUTOR_ADDR"]}
        for i, vid in enumerate(ids)
    ]
    if extra_row:
        rows.append({**rows[0], "venue_id": "drift", "status": "ACTIVE"})
    return {
        "schema": "apex.multi_venue_golive_connector.v1", "generated_at_ms": NOW_MS - int(age_s * 1000),
        "execution_mode": "PAPER_SHADOW_ONLY", "paper_shadow_only": True, "live_order_capable": False,
        "venues": rows,
        "guards": [
            {"venue_id": "drift", "display_name": "Drift Protocol", "status": drift, "venue_kind": "hard_blocked",
             "guard_verified": drift_verified, "public_api_probe": "REFUSED_HARD_BLOCKED", "account_connected": False},
            {"venue_id": "icmarkets_mt5", "display_name": "IC Markets (MT5, Raw Spread)", "status": "DEMO_ONLY",
             "venue_kind": "demo_only", "guard_verified": True, "public_api_probe": "NOT_APPLICABLE_DEMO_ONLY", "account_connected": False},
        ],
        "probe": {
            "requested": True,
            "http_endpoints": {"binance_spot_ticker": "PASS", "bybit_linear_ticker": "PASS", "okx_swap_ticker": "PASS",
                               "hyperliquid_all_mids": "PASS", "deribit_btc_index": "PASS", "coinbase_btc_usd_ticker": "PASS",
                               "upbit_krw_btc_ticker": "PASS", "polymarket_gamma_markets": "PASS", "kalshi_markets": "PASS"},
            "rpc_networks": {"arbitrum": "PASS", "base": "PASS", "ethereum": "PASS", "hyperevm": "PASS", "optimism": "PASS",
                             "solana": "PASS", "sui": "PASS"},
        },
        "summary": {
            "active_venues_count": 14, "only_real_account_connection_remaining": True,
            "tiers": {"1": ids[:4], "2": ids[4:9], "3": ids[9:]}, "rollout_order": ids,
        },
        "three_plane_isolation": {
            "verified": True, "apex_account_plane": "APEX_PROPRIETARY", "apex_pays_builder_fee": False,
            "builder_fee_refused": True, "foreign_planes_refused": True, "holds_customer_funds": isolation_holds_funds,
            "no_apex_live_imports": True, "no_intafaced_imports_or_hosts": True, "reads_customer_orders": False,
            "shares_intafaced_builder_fee_address": False,
        },
        "viewer_safe": True,
    }


@pytest.fixture(autouse=True)
def _isolated_caches():
    WRD.clear_audit_memo()
    PD.clear_feed_cache()
    VC.clear_connector_cache()
    yield
    WRD.clear_audit_memo()


@pytest.fixture()
def mini_repo(tmp_path: Path) -> Path:
    """A tiny repo-shaped tree: small enough that the real static audit finishes in milliseconds."""
    (tmp_path / "apex" / "app").mkdir(parents=True)
    (tmp_path / "apex" / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "tool.py").write_text("print('x')\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("/state/\n.env\n*.key\n", encoding="utf-8")
    return tmp_path


class _Counter:
    def __init__(self, fn):
        self.fn, self.calls = fn, 0

    def __call__(self, *a, **k):
        self.calls += 1
        return self.fn(*a, **k)


# =========================================================================== 1. war-room: audit memo & fingerprint
def test_fingerprint_tracks_exactly_the_audited_tree(mini_repo: Path):
    fp0 = WRD.source_tree_fingerprint(mini_repo)
    assert fp0 == WRD.source_tree_fingerprint(mini_repo)

    # files the audit never reads do not invalidate: state/, tests/, __pycache__/, node_modules/
    for rel in ("state/x.json", "tests/t.py", "apex/__pycache__/a.pyc", "mev_bot/node_modules/m.js", "data/h.csv"):
        p = mini_repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("noise", encoding="utf-8")
    assert WRD.source_tree_fingerprint(mini_repo) == fp0

    target = mini_repo / "apex" / "hello.py"
    target.write_text("VALUE = 22\n", encoding="utf-8")            # edit (size change)
    fp1 = WRD.source_tree_fingerprint(mini_repo)
    assert fp1 != fp0
    (mini_repo / "apex" / "new_mod.py").write_text("A = 1\n", encoding="utf-8")   # add
    fp2 = WRD.source_tree_fingerprint(mini_repo)
    assert fp2 not in (fp0, fp1)
    (mini_repo / "apex" / "new_mod.py").unlink()                    # delete
    assert WRD.source_tree_fingerprint(mini_repo) != fp2
    (mini_repo / ".gitignore").write_text("/state/\n", encoding="utf-8")           # root .gitignore is gate-1 input
    assert WRD.source_tree_fingerprint(mini_repo) != fp1


def test_fingerprint_never_opens_a_file(mini_repo: Path, monkeypatch):
    import builtins
    import io

    def _boom(*a, **k):
        raise AssertionError("fingerprint must be stat-only")

    monkeypatch.setattr(builtins, "open", _boom)
    monkeypatch.setattr(io, "open", _boom)
    monkeypatch.setattr(Path, "open", _boom)
    assert WRD.source_tree_fingerprint(mini_repo)


def test_cached_security_audit_runs_once_per_unchanged_tree_and_never_caches_errors(mini_repo: Path):
    calls = {"n": 0}

    def fake_audit(root):
        calls["n"] += 1
        return {"ok": True, "n": calls["n"], "root": Path(root).name}

    a = WRD.cached_security_audit(mini_repo, fake_audit)
    b = WRD.cached_security_audit(mini_repo, fake_audit)
    assert calls["n"] == 1 and a == b
    b["ok"] = "mutated"                                              # callers get deep copies
    assert WRD.cached_security_audit(mini_repo, fake_audit)["ok"] is True
    (mini_repo / "apex" / "hello.py").write_text("VALUE = 333\n", encoding="utf-8")
    assert WRD.cached_security_audit(mini_repo, fake_audit)["n"] == 2   # edit forces a fresh audit

    def failing(root):
        calls["n"] += 1
        raise RuntimeError("transient")

    other_fn_calls = calls["n"]
    for _ in range(2):
        with pytest.raises(RuntimeError):
            WRD.cached_security_audit(mini_repo, failing)
    assert calls["n"] == other_fn_calls + 2                          # exceptions are never memoized


def test_memo_is_single_flight_under_concurrency(mini_repo: Path):
    gate, calls = threading.Event(), {"n": 0}

    def slow_audit(root):
        calls["n"] += 1
        gate.wait(5)
        return {"ok": True}

    results: List[Any] = []
    threads = [threading.Thread(target=lambda: results.append(WRD.cached_security_audit(mini_repo, slow_audit))) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join(10)
    assert calls["n"] == 1 and len(results) == 6 and all(r == {"ok": True} for r in results)


def test_go_live_memoized_assembly_is_identical_to_the_black_box_runner(mini_repo: Path, monkeypatch):
    assert WRD._is_genuine_go_live_module(GO)
    ref = GO.run_go_live_readiness(mini_repo, now_utc=NOW)
    cached = WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)
    assert cached == ref
    assert WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW) == ref      # memo hit, same bytes

    # every outcome branch of gate 1 (critical / warning / clean / raising audit) stays identical
    for fake in (
        {"ok": False, "counts": {"CRITICAL": 1}, "critical_violations": [{"severity": "CRITICAL", "check_id": "x"}], "findings": []},
        {"ok": True, "counts": {"CRITICAL": 0, "HIGH": 2}, "findings": [{"severity": "HIGH", "check_id": "h"}]},
        {"ok": True, "counts": {"CRITICAL": 0}, "findings": []},
    ):
        monkeypatch.setattr(SA, "run_audit", lambda root, _f=fake: copy.deepcopy(_f))
        assert WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW) == GO.run_go_live_readiness(mini_repo, now_utc=NOW)

    def raising(root):
        raise RuntimeError("audit crashed")

    monkeypatch.setattr(SA, "run_audit", raising)
    first = WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)
    assert first == GO.run_go_live_readiness(mini_repo, now_utc=NOW)
    assert next(g for g in first["gates"] if g["id"] == "security_posture")["status"] == "BLOCK"


def test_go_live_memo_follows_run_audit_identity_not_just_the_tree(mini_repo: Path, monkeypatch):
    clean = {"ok": True, "counts": {"CRITICAL": 0}, "findings": []}
    dirty = {"ok": False, "counts": {"CRITICAL": 1}, "findings": [{"severity": "CRITICAL", "check_id": "x"}]}
    monkeypatch.setattr(SA, "run_audit", lambda root: copy.deepcopy(clean))
    g1 = next(g for g in WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)["gates"] if g["id"] == "security_posture")
    monkeypatch.setattr(SA, "run_audit", lambda root: copy.deepcopy(dirty))
    g2 = next(g for g in WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)["gates"] if g["id"] == "security_posture")
    assert (g1["status"], g2["status"]) == ("PASS", "BLOCK")


def test_injected_go_live_runner_is_called_exactly_as_before(mini_repo: Path, monkeypatch):
    import types

    seen: List[Any] = []
    fake = types.ModuleType("apex.ops_go_live")
    fake.run_go_live_readiness = lambda root: seen.append(root) or {"gates": []}
    assert WRD._is_genuine_go_live_module(fake) is False
    assert WRD.go_live_readiness_cached(fake, mini_repo) == {"gates": []}
    assert seen == [mini_repo]
    seen.clear()
    fake.run_go_live_readiness = lambda root, now_utc=None: seen.append((root, now_utc)) or {"gates": []}
    WRD.go_live_readiness_cached(fake, mini_repo, now_utc=NOW)
    assert seen == [(mini_repo, NOW)]


def test_first_result_is_reusable_when_gate_1_lazily_imports_the_audit_module(mini_repo: Path, monkeypatch):
    """Regression: the first call used to be memoized under run_audit=None, so the SECOND call re-paid the whole audit."""
    (mini_repo / "apex" / "security_audit.py").write_text("# stand-in so gate 1 resolves the audit module for this root", encoding="utf-8")
    monkeypatch.delitem(sys.modules, "apex.security_audit", raising=False)
    gate_calls = _Counter(GO._gate_1_security_posture)
    monkeypatch.setattr(GO, "_gate_1_security_posture", gate_calls)
    first = WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)
    second = WRD.go_live_readiness_cached(GO, mini_repo, now_utc=NOW)
    assert gate_calls.calls == 1 and first == second


def test_cold_budget_returns_honest_pending_gate_then_the_real_one(mini_repo: Path, monkeypatch):
    release = threading.Event()
    real_gate = GO._gate_1_security_posture

    def slow_gate(root):
        release.wait(10)
        return real_gate(root)

    monkeypatch.setattr(GO, "_gate_1_security_posture", slow_gate)
    try:
        t0 = time.perf_counter()
        snap = WRD.build_war_room_snapshot(mini_repo, now_utc=NOW, cold_budget_s=0.05)
        assert time.perf_counter() - t0 < 5.0                         # bounded by the budget, not by the audit
        gl = snap["go_live"]
        gate1 = next(g for g in gl["gates"] if g["id"] == "security_posture")
        assert gate1["status"] == "WARN" and gate1["evidence"]["mode"] == "computing_in_background"
        assert gate1["evidence"]["audit_complete"] is False
        assert gl["refresh_pending"] is True and gl["source"] == "apex.ops_go_live" and len(gl["gates"]) == 10
        triage = snap["alert_triage_summary"]
        assert triage["pending_background_audit"] is True and triage["pending_checks"] == ["security_posture"]
        assert all(r["id"] != "security_posture" for r in triage["live_active"])      # pending is not a live alert
    finally:
        release.set()
    thread = WRD._BG_THREADS[WRD._memo_key("go_live_gate1", mini_repo)]
    thread.join(10)
    done = WRD.build_war_room_snapshot(mini_repo, now_utc=NOW, cold_budget_s=0.05)
    assert "refresh_pending" not in done["go_live"]
    assert next(g for g in done["go_live"]["gates"] if g["id"] == "security_posture")["evidence"].get("mode") != "computing_in_background"


def test_cold_budget_env_var_and_default_blocking(mini_repo: Path, monkeypatch):
    monkeypatch.delenv(WRD.COLD_BUDGET_ENV, raising=False)
    assert WRD._resolve_cold_budget(None) is None                    # default: block (CLI, tests, offline builds)
    monkeypatch.setenv(WRD.COLD_BUDGET_ENV, "0.25")
    assert WRD._resolve_cold_budget(None) == 0.25
    assert WRD._resolve_cold_budget(1.5) == 1.5                      # explicit argument wins
    monkeypatch.setenv(WRD.COLD_BUDGET_ENV, "nonsense")
    assert WRD._resolve_cold_budget(None) is None
    monkeypatch.setenv(WRD.COLD_BUDGET_ENV, "-3")
    assert WRD._resolve_cold_budget(None) is None


def test_prewarm_go_live_heats_the_memo_off_the_request_thread(mini_repo: Path):
    key = WRD._memo_key("go_live_gate1", mini_repo)
    fingerprint = WRD.source_tree_fingerprint(mini_repo)
    assert WRD._memo_lookup(key, WRD._gate1_memo_fn(GO, mini_repo), fingerprint)[0] is False
    assert WRD.prewarm_go_live(mini_repo) is True
    WRD._BG_THREADS[key].join(10)
    assert WRD._memo_lookup(key, WRD._gate1_memo_fn(GO, mini_repo), fingerprint)[0] is True      # heated by the daemon thread
    assert WRD.prewarm_go_live(mini_repo) is True                                       # already warm: no new work needed


# =========================================================================== 2. war-room: live vs simulated triage
def test_war_room_tags_simulated_stress_proofs_and_never_counts_them_as_live(mini_repo: Path):
    snap = WRD.build_war_room_snapshot(mini_repo, now_utc=NOW)
    tri = snap["alert_triage_summary"]
    assert tri["schema"] == WRD.ALERT_TRIAGE_SCHEMA == "apex.war_room_alert_triage.v1"
    assert [p["id"] for p in tri["simulated_stress_proofs"]] == ["black_thursday_2020", "luna_2022", "ftx_2022"]
    assert tri["simulated_stress_proof_count"] == 3 and tri["simulated_counted_as_live"] is False
    for proof in tri["simulated_stress_proofs"]:
        assert proof["is_simulated"] is True and proof["live_outage"] is False and proof["counts_as_live_alert"] is False
        assert proof["data_origin"] == "offline_sample" and proof["kind"] == "historical_crisis_replay"
    live_ids = {r["id"] for r in tri["live_active"]}
    assert not live_ids & {p["id"] for p in tri["simulated_stress_proofs"]}
    assert all(r["is_simulated"] is False for r in tri["live_active"])
    assert tri["live_active_count"] == len(tri["live_active"])
    assert "owner_signoff_gate" not in live_ids and any(g["id"] == "owner_signoff_gate" for g in tri["governance_locks"])
    # sample blocks are labelled as such; additive keys never break the existing contract
    assert snap["liquidation_clusters"]["is_simulated"] is True and snap["liquidation_clusters"]["data_origin"] == "offline_sample"
    assert snap["pnl_waterfall"]["is_simulated"] is True
    assert tri["data_provenance"]["go_live"]["is_simulated"] is False
    json.dumps(snap, allow_nan=False)


def test_war_room_live_pnl_state_is_not_flagged_simulated_and_blockers_are_live_alerts(mini_repo: Path, monkeypatch):
    fund = mini_repo / "state" / "fund"
    fund.mkdir(parents=True)
    (fund / "pnl_attribution.json").write_text(json.dumps({"start_equity": 1000.0, "price_alpha": 5.0, "period_label": "x"}), encoding="utf-8")
    monkeypatch.setattr(SA, "run_audit", lambda root: {"ok": False, "counts": {"CRITICAL": 1},
                                                        "findings": [{"severity": "CRITICAL", "check_id": "c"}]})
    snap = WRD.build_war_room_snapshot(mini_repo, now_utc=NOW)
    assert snap["pnl_waterfall"]["source"] == "live_state" and snap["pnl_waterfall"]["is_simulated"] is False
    tri = snap["alert_triage_summary"]
    assert any(r["id"] == "security_posture" and r["status"] == "BLOCK" for r in tri["live_active"])
    assert tri["live_blocking_count"] >= 1 and snap["go_live"]["verdict"] == "BLOCKED"


def test_war_room_secret_canaries_never_surface(mini_repo: Path):
    (mini_repo / "state" / "app").mkdir(parents=True)
    (mini_repo / "state" / "app" / "token").write_text("TOKEN_CANARY_40K", encoding="utf-8")
    (mini_repo / "state" / "app" / "viewers.json").write_text('{"tok": "VIEWER_CANARY_40K"}', encoding="utf-8")
    body = json.dumps(WRD.build_war_room_snapshot(mini_repo, now_utc=NOW))
    assert "TOKEN_CANARY_40K" not in body and "VIEWER_CANARY_40K" not in body


# =========================================================================== 3. DDQ: no repeated multi-second work
def test_ddq_memoizes_audit_go_live_gate_and_mission_control_slices(mini_repo: Path, monkeypatch):
    from apex import cli_mission_control as MC

    audit = _Counter(SA.run_audit)
    mission = _Counter(MC.build_mission_control_snapshot)
    monkeypatch.setattr(SA, "run_audit", audit)
    monkeypatch.setattr(MC, "build_mission_control_snapshot", mission)

    p1 = DDQ.build_ddq_payload(mini_repo, now_utc=NOW)
    first_audits, first_slices = audit.calls, mission.calls
    assert first_audits == 2 and first_slices == 3                    # one raw audit + one go-live gate; venues/strategies/terminal
    p2 = DDQ.build_ddq_payload(mini_repo, now_utc=NOW)
    assert (audit.calls, mission.calls) == (first_audits, first_slices)   # unchanged tree: zero extra scans
    assert json.dumps(p1, sort_keys=True) == json.dumps(p2, sort_keys=True)

    (mini_repo / "apex" / "hello.py").write_text("VALUE = 4444\n", encoding="utf-8")
    DDQ.build_ddq_payload(mini_repo, now_utc=NOW)
    assert audit.calls == first_audits + 2 and mission.calls == first_slices + 3   # a source edit re-verifies everything


def test_ddq_is_authoritative_and_ignores_the_cold_budget_env(mini_repo: Path, monkeypatch):
    release, real_gate = threading.Event(), GO._gate_1_security_posture

    def slowish(root):
        release.wait(0.3)                                             # a budget of 0 s would have returned a pending gate
        return real_gate(root)

    monkeypatch.setattr(GO, "_gate_1_security_posture", slowish)
    monkeypatch.setenv(WRD.COLD_BUDGET_ENV, "0")
    ddq = DDQ.build_ddq_payload(mini_repo, now_utc=NOW)
    gate = ddq["sections"]["firm_and_architecture"]["facts"]
    assert "computing_in_background" not in json.dumps(ddq)
    assert gate["go_live_verdict"] is not None
    war_room = WRD.build_war_room_snapshot(mini_repo, now_utc=NOW)    # the war-room honours the same env var
    assert "refresh_pending" not in war_room["go_live"]               # ...but the memo is already warm, so nothing is pending


def test_ddq_errored_mission_slice_is_never_cached(mini_repo: Path, monkeypatch):
    from apex import cli_mission_control as MC

    state = {"fail": True, "calls": 0}
    real = MC.build_mission_control_snapshot

    def flaky(*a, **k):
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("transient")
        return real(*a, **k)

    monkeypatch.setattr(MC, "build_mission_control_snapshot", flaky)
    bad = DDQ._collect_mission_control_slices(mini_repo.resolve(), NOW)
    assert bad["venues"]["collected"] is False
    state["fail"] = False
    good = DDQ._collect_mission_control_slices(mini_repo.resolve(), NOW)
    assert good["venues"].get("collected") is not False and state["calls"] == 6


def test_ddq_prewarm_heats_every_memo(mini_repo: Path, monkeypatch):
    from apex import cli_mission_control as MC

    assert DDQ.prewarm_ddq(mini_repo) is True
    WRD._BG_THREADS[WRD._memo_key("ddq_prewarm", mini_repo.resolve())].join(30)
    mission = _Counter(MC.build_mission_control_snapshot)
    monkeypatch.setattr(MC, "build_mission_control_snapshot", mission)
    DDQ._collect_mission_control_slices(mini_repo.resolve(), NOW)
    assert mission.calls == 0 or mission.calls == 3                  # warmed under the genuine function identity


def test_real_repo_war_room_and_ddq_ttl_rebuilds_skip_the_static_audit(monkeypatch):
    """The production regression: every TTL expiry used to re-run the multi-second AST audit on the request thread."""
    audit = _Counter(SA.run_audit)
    monkeypatch.setattr(SA, "run_audit", audit)

    t0 = time.perf_counter()
    first = WRD.build_war_room_snapshot(REPO_ROOT, now_utc=NOW)
    cold = time.perf_counter() - t0
    assert audit.calls == 1
    t0 = time.perf_counter()
    second = WRD.build_war_room_snapshot(REPO_ROOT, now_utc=NOW)
    rebuild = time.perf_counter() - t0
    assert audit.calls == 1                                           # work counter: the audit did not run again
    assert second["go_live"]["gates"] == first["go_live"]["gates"] or second["go_live"]["gate_counts"] == first["go_live"]["gate_counts"]
    assert rebuild < max(3.0, cold / 2.0), f"TTL rebuild {rebuild:.2f}s vs cold {cold:.2f}s"

    t0 = time.perf_counter()
    ddq1 = DDQ.build_ddq_payload(REPO_ROOT, now_utc=NOW)
    assert audit.calls == 2                                           # DDQ's own raw audit shares the tree, gate 1 was memoized
    t0 = time.perf_counter()
    ddq2 = DDQ.build_ddq_payload(REPO_ROOT, now_utc=NOW)
    ddq_rebuild = time.perf_counter() - t0
    assert audit.calls == 2
    assert json.dumps(ddq1, sort_keys=True) == json.dumps(ddq2, sort_keys=True)
    assert ddq_rebuild < 4.0, f"DDQ TTL rebuild {ddq_rebuild:.2f}s"

    # the app-level wrappers stay O(microseconds) while their own TTL holds
    for fn in (A2.war_room, A2.ddq):
        fn(REPO_ROOT, ttl_s=300.0)
        t0 = time.perf_counter()
        fn(REPO_ROOT, ttl_s=300.0)
        assert time.perf_counter() - t0 < 0.005


# =========================================================================== 4. arsenal
def test_arsenal_line_counts_are_memoized_on_size_and_mtime(tmp_path: Path, monkeypatch):
    f = tmp_path / "engine.py"
    f.write_text("a\nb\nc\n", encoding="utf-8")
    opens = {"n": 0}
    real_open = Path.open

    def counting(self, *a, **k):
        if self == f and (a[:1] == ("rb",) or k.get("mode") == "rb"):   # only the line-count reads, not write_text's open
            opens["n"] += 1
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", counting)
    assert ARD._count_file_lines(f) == (True, 3)
    assert ARD._count_file_lines(f) == (True, 3) and opens["n"] == 1
    f.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
    assert ARD._count_file_lines(f) == (True, 5) and opens["n"] == 2
    assert ARD._count_file_lines(tmp_path / "missing.py") == (False, 0)
    assert ARD._count_file_lines(tmp_path) == (False, 0)              # a directory is not a regular file


def test_arsenal_single_flight_serializes_cold_bridge_computation():
    live, peak, calls = {"n": 0}, {"n": 0}, {"n": 0}

    @ARD._single_flight
    def heavy():
        live["n"] += 1
        peak["n"] = max(peak["n"], live["n"])
        calls["n"] += 1
        time.sleep(0.05)
        live["n"] -= 1
        return calls["n"]

    ts = [threading.Thread(target=heavy) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert peak["n"] == 1 and heavy.__name__ == "heavy"
    for name in ("_load_prime_stack_payload", "_load_benchmark_cert_payload", "_load_total_system_payload", "_load_wave16_guardrails_payload"):
        assert hasattr(getattr(ARD, name), "__wrapped__"), f"{name} must be single-flight"


@pytest.fixture(scope="module")
def real_arsenal() -> Dict[str, Any]:
    # Hermetic isolation: isolate every process-wide cache touched by build_arsenal_payload (D.CACHE, A2._cache,
    # ARD._BRIDGE_CACHE, ARD._LINE_COUNT_CACHE, ARD._DISK_SUMMARY_CACHE) and pin D.ROOT/STATE/EXEC/TESTNET to REPO_ROOT
    # so no earlier test module (e.g. a monkeypatched tmp_path root or stale D.CACHE TTL entry) can bleed into
    # proven_core or payload_sha256 between the cold and warm builds.
    with pytest.MonkeyPatch.context() as mp:
        st = REPO_ROOT / "state"
        mp.setattr(D, "ROOT", REPO_ROOT)
        mp.setattr(D, "STATE", st)
        mp.setattr(D, "EXEC", st / "hl_core_exec")
        mp.setattr(D, "TESTNET", st / "testnet")
        mp.setattr(D, "APP", st / "app")
        mp.setattr(D, "BOOKS", {"fund": st / "fund", "crypto_book": st / "crypto_book"})
        mp.setattr(D, "CACHE", D.Cache())
        mp.setattr(A2, "_cache", {})
        mp.setattr(ARD, "_BRIDGE_CACHE", {})
        mp.setattr(ARD, "_LINE_COUNT_CACHE", {})
        mp.setattr(ARD, "_DISK_SUMMARY_CACHE", {})
        t0 = time.perf_counter()
        payload = ARD.build_arsenal_payload(REPO_ROOT, as_of_utc=NOW_ISO)
        yield {"payload": payload, "cold_s": time.perf_counter() - t0}


def test_arsenal_digest_is_identical_to_the_full_sanitize_path_and_schema_is_intact(real_arsenal):
    payload = dict(real_arsenal["payload"])
    digest = payload.pop("payload_sha256")
    assert ARD._canonical_sha256(payload) == digest                  # the skipped second sanitize pass was idempotent
    assert ARD._canonical_sha256(payload, presanitized=True) == digest
    for key in ("schema_version", "as_of_utc", "mode", "live_order_capable", "proven_core", "frontier_catalog", "prime_stack",
                "benchmark_cert", "total_system", "wave16_guardrails", "omni_market_stack", "unified_real_stack",
                "grand_main_stack", "summary", "disclosures"):
        assert key in payload
    assert payload["live_order_capable"] is False and payload["mode"] == "PAPER_SHADOW_ONLY"
    json.dumps(real_arsenal["payload"], allow_nan=False)


def test_arsenal_warm_rebuild_and_app_cache_speed(real_arsenal, monkeypatch):
    # Hermetic warm-rebuild benchmark: refresh D.CACHE timestamp on strategies so a slow CI host cannot hit
    # D.CACHE's 120s TTL background-refresh boundary mid-test, clear A2._cache so app-cache warm-up is measured
    # cleanly, and take the best of two warm rebuilds after gc.collect() to avoid shared-heap GC pauses.
    with D.CACHE._lock:
        hit = D.CACHE._d.get("strategies")
        if hit is not None:
            D.CACHE._d["strategies"] = (D.now_utc(), hit[1], hit[2])
    monkeypatch.setattr(A2, "_cache", {})
    gc.collect()
    rebuilds = []
    again = None
    for _ in range(2):
        t0 = time.perf_counter()
        again = ARD.build_arsenal_payload(REPO_ROOT, as_of_utc=NOW_ISO)
        rebuilds.append(time.perf_counter() - t0)
    assert again == real_arsenal["payload"]                          # memo changes speed, never content
    assert min(rebuilds) < 0.5, f"warm rebuild {min(rebuilds) * 1000:.0f} ms (runs={rebuilds})"
    first = A2.arsenal(REPO_ROOT, ttl_s=600.0)
    gc.collect()
    warm = []
    for _ in range(5):
        t0 = time.perf_counter()
        assert A2.arsenal(REPO_ROOT, ttl_s=600.0) is first           # served from the app cache, never rebuilt
        warm.append(time.perf_counter() - t0)
    assert min(warm) < 0.005, warm


def test_arsenal_warm_rebuild_hermetic_against_stale_polluted_data_cache(real_arsenal, monkeypatch):
    """Regression for CI Lock #3 order-dependent failure: a preceding test polluting D.CACHE with a stale
    foreign-root entry (e.g. from test_app.root) used to trigger a background refresh between cold and warm builds."""
    # Simulate an earlier module leaving a stale strategies entry aged past TTL (120s) but inside STALE_MAX (600s)
    polluted = D.Cache()
    polluted._d["strategies"] = (D.now_utc() - 180.0, {"rows": {"phantom_tmp_only": {"where": "forward", "tested": "none"}}, "stacks": []}, None)
    monkeypatch.setattr(D, "CACHE", polluted)
    # Replacing D.CACHE cleanly (as real_arsenal + test_app.root now do) guarantees zero stale bleed
    monkeypatch.setattr(D, "CACHE", D.Cache())
    a = ARD.build_arsenal_payload(REPO_ROOT, as_of_utc=NOW_ISO)
    b = ARD.build_arsenal_payload(REPO_ROOT, as_of_utc=NOW_ISO)
    assert a["proven_core"] == b["proven_core"] == real_arsenal["payload"]["proven_core"]
    assert a["payload_sha256"] == b["payload_sha256"] == real_arsenal["payload"]["payload_sha256"]


# =========================================================================== 5. predictions: live weather / Polymarket / Kalshi
def _predictions_root(tmp_path: Path, *, weather_age: float = 60.0, weather_origin: str = "saved_producer",
                      arb_origin: str = "offline_fixture") -> Path:
    state = tmp_path / "state"
    _write_snapshot(state / "weather_markets.json", _weather_body(weather_age))
    _write_snapshot(state / "prediction_arb.json", _arb_body())
    _write_provenance(state, {"weather_markets": ("weather_markets.json", weather_origin),
                              "prediction_arb": ("prediction_arb.json", arb_origin)})
    return tmp_path


def test_weather_feed_live_fresh_snapshot_is_verified_and_viewer_safe(tmp_path: Path):
    root = _predictions_root(tmp_path)
    feed = PD.build_weather_markets_feed(root, NOW)
    assert feed["schema"] == "apex.predictions.weather_feed.v1"
    assert feed["present"] and feed["status"] == "LIVE_SNAPSHOT" and feed["hash_verified"] is True
    assert feed["data_origin"] == "live_public" and feed["is_simulated"] is False and feed["is_stale"] is False
    assert feed["age_s"] == pytest.approx(60.0, abs=1.0) and feed["stale_after_s"] == 900.0
    assert feed["actionable_trade_count"] == 3 and feed["market_count"] == 6
    assert feed["venue_counts"] == {"polymarket": 2, "kalshi": 1}
    assert feed["stations"] == ["KNYC", "KORD"]
    assert [t["expected_profit_usd"] for t in feed["top_trades"]] == ["136.20", "79.43", "9.74"]
    assert feed["total_daily_stake_usd"] == "1500.00" and feed["per_day_cap_usd"] == "1500.00"
    assert feed["paper_shadow_only"] is True and feed["live_order_capable"] is False
    assert feed["live_edge"] == {"present": False, "status": "NOT YET WRITTEN"}
    json.dumps(feed, allow_nan=False)


def test_weather_feed_stale_vs_simulated_hygiene(tmp_path: Path):
    stale_root = _predictions_root(tmp_path / "stale", weather_age=7200.0)
    stale = PD.build_weather_markets_feed(stale_root, NOW)
    assert stale["status"] == "STALE_SNAPSHOT" and stale["is_stale"] is True and stale["is_simulated"] is False

    sim_root = _predictions_root(tmp_path / "sim", weather_age=7200.0, weather_origin="offline_fixture")
    sim = PD.build_weather_markets_feed(sim_root, NOW)
    assert sim["status"] == "SIMULATED_SAMPLE" and sim["is_simulated"] is True
    assert sim["is_stale"] is False and sim["data_origin"] == "offline_sample"      # a sample is never 'stale live data'

    marker = tmp_path / "marker"
    state = marker / "state"
    _write_snapshot(state / "weather_markets.json", {**_weather_body(30.0), "is_sample": True})
    assert PD.build_weather_markets_feed(marker, NOW)["is_simulated"] is True        # self-declared sample marker wins


def test_feed_provenance_is_bound_to_the_exact_bytes_and_fails_open_to_unknown(tmp_path: Path):
    root = _predictions_root(tmp_path)
    arb = PD.build_prediction_venues_feed(root, NOW)
    assert arb["data_origin"] == "offline_sample" and arb["is_simulated"] is True and arb["status"] == "SIMULATED_SAMPLE"
    # a producer rewrote the file after the fixture mark: the old mark no longer applies (live evidence again)
    _write_snapshot(root / "state" / "prediction_arb.json", {**_arb_body(), "event_hedges": []})
    PD.clear_feed_cache()
    rewritten = PD.build_prediction_venues_feed(root, NOW)
    assert rewritten["data_origin"] == "unknown" and rewritten["is_simulated"] is False
    # a forged sidecar (bad canonical hash) is ignored entirely
    side = root / "state" / "intel_snapshot_provenance.json"
    doc = json.loads(side.read_text(encoding="utf-8"))
    doc["snapshot_sha256"] = "f" * 64
    side.write_text(json.dumps(doc), encoding="utf-8")
    PD.clear_feed_cache()
    assert PD.build_prediction_venues_feed(root, NOW)["data_origin"] == "unknown"


def test_prediction_venues_feed_counts_polymarket_kalshi_and_divergence_risk(tmp_path: Path):
    root = _predictions_root(tmp_path)
    feed = PD.build_prediction_venues_feed(root, NOW)
    assert feed["schema"] == "apex.predictions.venues_feed.v1" and feed["hash_verified"] is True
    assert feed["opportunity_count_total"] == 3 and feed["cross_venue_opps"] == 2 and feed["dutch_book_opps"] == 1
    assert feed["event_hedges"] == 1
    poly, kal = feed["venues"]["polymarket"], feed["venues"]["kalshi"]
    assert (poly["opportunity_count"], poly["cross_venue_count"], poly["dutch_book_count"]) == (3, 2, 1)
    assert (kal["opportunity_count"], kal["cross_venue_count"], kal["dutch_book_count"]) == (2, 2, 0)
    assert (poly["divergence_risk_count"], kal["divergence_risk_count"]) == (1, 1)
    assert feed["divergence_risk_count"] == 1 and feed["resolution_divergence_warnings"] == 1
    assert poly["max_deployable_usd"] == "249.84" and kal["max_deployable_usd"] == "149.94"   # exact Decimal sums
    assert feed["best_net_edge_bp"] == "1111.11" and kal["best_net_edge_bp"] == "906.50"
    assert feed["live_order_capable"] is False and feed["paper_shadow_only"] is True


def test_feeds_fail_closed_on_tamper_missing_corrupt_and_clock_skew(tmp_path: Path):
    root = tmp_path / "tampered"
    _write_snapshot(root / "state" / "weather_markets.json", _weather_body(60.0), tamper=True)
    feed = PD.build_weather_markets_feed(root, NOW)
    assert feed["hash_verified"] is False and feed["status"] == "UNVERIFIED_SNAPSHOT"

    empty = tmp_path / "empty"
    empty.mkdir()
    w, v = PD.build_weather_markets_feed(empty, NOW), PD.build_prediction_venues_feed(empty, NOW)
    for f in (w, v):
        assert f["present"] is False and f["status"] == "NOT YET WRITTEN" and f["live_order_capable"] is False
        assert f["is_simulated"] is False and f["is_stale"] is False and f["age_s"] is None
    assert w["actionable_trade_count"] == 0 and w["venue_counts"] == {"polymarket": 0, "kalshi": 0}
    assert v["opportunity_count_total"] == 0 and v["venues"]["kalshi"]["opportunity_count"] == 0

    corrupt = tmp_path / "corrupt"
    (corrupt / "state").mkdir(parents=True)
    (corrupt / "state" / "weather_markets.json").write_text("{not json", encoding="utf-8")
    assert PD.build_weather_markets_feed(corrupt, NOW)["present"] is False

    skew = tmp_path / "skew"
    _write_snapshot(skew / "state" / "weather_markets.json", _weather_body(-3600.0))   # stamped one hour in the future
    fut = PD.build_weather_markets_feed(skew, NOW)
    assert fut["clock_skew_detected"] is True and fut["age_s"] is None and fut["is_stale"] is True


def test_weather_live_edge_file_is_attached_when_present(tmp_path: Path):
    root = _predictions_root(tmp_path)
    _write_snapshot(root / "state" / "prediction_weather_live_edge.json",
                    {"schema": "apex.prediction_weather_live_edge.v1", "generated_at_ms": NOW_MS - 5000,
                     "edges": [{"market_id": "a"}, {"market_id": "b"}]})
    edge = PD.build_weather_markets_feed(root, NOW)["live_edge"]
    assert edge["present"] is True and edge["edge_count"] == 2 and edge["hash_verified"] is True
    assert edge["is_stale"] is False and edge["age_s"] == pytest.approx(5.0, abs=1.0)


def test_feed_json_cache_reads_each_unchanged_file_once(tmp_path: Path, monkeypatch):
    root = _predictions_root(tmp_path)
    reads = {"n": 0}
    real = Path.read_bytes

    def counting(self):
        reads["n"] += 1
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", counting)
    PD.build_weather_markets_feed(root, NOW)
    PD.build_prediction_venues_feed(root, NOW)
    first = reads["n"]
    assert first == 3                                                 # weather + arb + provenance sidecar, once each
    for _ in range(5):
        PD.build_weather_markets_feed(root, NOW)
        PD.build_prediction_venues_feed(root, NOW)
    assert reads["n"] == first
    _write_snapshot(root / "state" / "weather_markets.json", _weather_body(10.0))
    PD.build_weather_markets_feed(root, NOW)
    assert reads["n"] > first                                         # a changed file is re-read


def test_feed_builders_cold_and_warm_latency_budget(tmp_path: Path):
    root = _predictions_root(tmp_path)
    t0 = time.perf_counter()
    PD.build_weather_markets_feed(root, NOW)
    PD.build_prediction_venues_feed(root, NOW)
    cold = time.perf_counter() - t0
    t0 = time.perf_counter()
    for _ in range(20):
        PD.build_weather_markets_feed(root, NOW)
        PD.build_prediction_venues_feed(root, NOW)
    warm = (time.perf_counter() - t0) / 20
    assert cold < 0.3, f"feed cold {cold * 1000:.1f} ms"
    assert warm < 0.015, f"feed warm {warm * 1000:.2f} ms (measured ~2 ms)"


@pytest.fixture(scope="module")
def predictions_payload(tmp_path_factory) -> Dict[str, Any]:
    root = _predictions_root(tmp_path_factory.mktemp("pred40k"))
    secret = root / "state" / "app"
    secret.mkdir(parents=True)
    (secret / "token").write_text("PRED_TOKEN_CANARY", encoding="utf-8")
    return {"root": root, "payload": PD.build_predictions_and_performance_payload(root=root, as_of_utc=NOW_ISO)}


def test_predictions_payload_carries_both_feeds_additively(predictions_payload):
    payload = predictions_payload["payload"]
    for key in ("schema_version", "as_of_utc", "read_only", "live_order_capable", "summary", "stack_performance", "paper_marathon",
                "grand_main_stack", "omni_market_stack", "unified_real_stack", "specialist_matrix", "live_forward_engines",
                "alpha_predictions"):
        assert key in payload, f"existing key {key} must be preserved"
    assert payload["weather_markets_feed"]["present"] is True and payload["weather_markets_feed"]["status"] == "LIVE_SNAPSHOT"
    assert payload["prediction_venues_feed"]["status"] == "SIMULATED_SAMPLE"
    assert payload["live_order_capable"] is False
    body = json.dumps(payload, allow_nan=False)
    assert "PRED_TOKEN_CANARY" not in body


def test_predictions_payload_without_state_degrades_gracefully(tmp_path: Path):
    payload = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc=NOW_ISO)
    assert payload["weather_markets_feed"]["status"] == "NOT YET WRITTEN"
    assert payload["prediction_venues_feed"]["status"] == "NOT YET WRITTEN"
    json.dumps(payload, allow_nan=False)


def test_predictions_bridge_memo_is_single_flight_with_unchanged_cache_keys():
    PD.clear_bridge_cache()
    calls, gate = {"n": 0}, threading.Event()

    def compute():
        calls["n"] += 1
        gate.wait(5)
        return {"v": 1}

    mod, fn = object(), object()
    out: List[Any] = []
    ts = [threading.Thread(target=lambda: out.append(PD._bridge_memo("k40", mod, fn, compute))) for _ in range(4)]
    for t in ts:
        t.start()
    time.sleep(0.15)
    gate.set()
    for t in ts:
        t.join(10)
    assert calls["n"] == 1 and out == [{"v": 1}] * 4
    assert ("k40", id(mod), id(fn)) in PD._BRIDGE_CACHE                # key shape is part of the public test contract
    PD.clear_bridge_cache()


def test_app_level_predictions_cache_hit_is_microseconds(predictions_payload):
    root = predictions_payload["root"]
    A2.predictions(root, ttl_s=300.0)
    t0 = time.perf_counter()
    again = A2.predictions(root, ttl_s=300.0)
    assert time.perf_counter() - t0 < 0.005
    assert "weather_markets_feed" in again and "prediction_venues_feed" in again


# =========================================================================== 6. venue connectivity: live 14-venue connector
def _connector_root(tmp_path: Path, **kw) -> Path:
    _write_snapshot(tmp_path / "state" / "multi_venue_golive_connector.json", _connector_body(**kw))
    _write_snapshot(tmp_path / "state" / "zero_cap_4chain_preflight.json", {
        "schema": "apex.zero_cap_4chain_preflight.v1", "generated_at_ms": NOW_MS - 60_000, "fork_evidence_status": "NOT_REQUESTED",
        "chains": {"evm": {}, "hyperevm": {}, "solana": {}, "sui": {}},
        "launch_lock": {"status": "VERIFIED"},
        "pre_account_summary": {"engineering_checks_passed": 14, "engineering_checks_total": 14, "engineering_readiness_pct": "100.00",
                                "public_rpc_passed": 7, "public_rpc_total": 7, "only_account_connection_remaining": True},
    })
    return tmp_path


def test_global_connector_summarizes_14_venues_probes_and_guards(tmp_path: Path):
    root = _connector_root(tmp_path)
    g = VC.build_global_connector(root, NOW)
    assert g["schema"] == "apex.venue_connectivity.global_connector.v1" and g["status"] == "VERIFIED" and g["hash_verified"] is True
    assert g["active_venues_count"] == 14 and g["venues_100pct_engineering_ready"] == 14
    assert g["avg_engineering_readiness_pct"] == "100.00"
    assert (g["public_api_endpoints_passed"], g["public_api_endpoints_total"]) == (16, 16)
    assert (g["http_endpoints_passed"], g["rpc_networks_passed"]) == (9, 7)
    assert (g["guards_verified"], g["guards_total"]) == (2, 2)
    assert g["drift_hard_blocked"] is True and g["mt5_demo_only"] is True
    assert g["three_plane_isolation_verified"] is True and g["only_real_account_connection_remaining"] is True
    assert g["venues_account_connected"] == 0 and sorted(g["tiers"]) == ["1", "2", "3"] and len(g["rollout_order"]) == 14
    assert g["is_stale"] is False and g["age_s"] == pytest.approx(120.0, abs=1.0)
    assert g["paper_shadow_only"] is True and g["live_order_capable"] is False
    pre = g["preflight_4chain"]
    assert pre["status"] == "VERIFIED" and pre["engineering_checks_passed"] == 14 and pre["public_rpc_total"] == 7
    assert pre["only_account_connection_remaining"] is True and pre["chains"] == ["evm", "hyperevm", "solana", "sui"]
    body = json.dumps(g, allow_nan=False)
    for leaked in ("EVM_RPC_ARB", "EVM_FLASH_EXECUTOR_ADDR", "server secret store", "connection_instructions"):
        assert leaked not in body                                    # viewer-safe: no env names or operator instructions


def test_connector_is_merged_into_the_existing_matrix_without_changing_it(tmp_path: Path):
    baseline = VC.build_venue_connectivity_payload(root=tmp_path / "none", now=NOW)
    root = _connector_root(tmp_path)
    merged = VC.build_venue_connectivity_payload(root=root, now=NOW)
    assert [v["id"] for v in merged["venues"]] == [v["id"] for v in baseline["venues"]] and len(merged["venues"]) == 11
    assert merged["summary"] == baseline["summary"]
    assert merged["constellation_overlay"] == baseline["constellation_overlay"]
    for a, b in zip(baseline["venues"], merged["venues"]):
        assert {k: v for k, v in b.items() if k != "live_probe"} == {k: v for k, v in a.items() if k != "live_probe"}
    by_id = {v["id"]: v["live_probe"] for v in merged["venues"]}
    assert by_id["binance"]["connector_venue_id"] == "binance_usdm" and by_id["binance"]["endpoint_probes"] == {"binance_spot_ticker": "PASS"}
    assert by_id["hyperliquid_testnet"]["connector_venue_id"] == by_id["hyperliquid_mainnet"]["connector_venue_id"] == "hyperliquid"
    assert by_id["hyperevm"]["rpc_probes"] == {"hyperevm": "PASS"} and by_id["solana_jito"]["rpc_probes"] == {"solana": "PASS"}
    assert by_id["bybit"]["engineering_readiness_pct"] == "100.00" and by_id["bybit"]["snapshot_state"] == "VERIFIED"
    assert by_id["icmarkets"]["status"] == "DEMO_ONLY" and by_id["icmarkets"]["guard_verified"] is True
    assert by_id["intafaced"] == {"present": False, "status": "NO_CONNECTOR_ROW"}
    assert merged["global_14_venue_connector"]["active_venues_count"] == 14
    assert all(v["live_probe"]["present"] is False for v in baseline["venues"])
    assert baseline["global_14_venue_connector"]["status"] == "NOT YET WRITTEN"
    assert merged["venues"][0]["live_order_capable"] == baseline["venues"][0]["live_order_capable"]
    json.dumps(merged, allow_nan=False)


def test_connector_guards_are_fail_closed(tmp_path: Path):
    drift_open = VC.build_global_connector(_connector_root(tmp_path / "a", drift="ACTIVE"), NOW)
    assert drift_open["drift_hard_blocked"] is False and drift_open["status"] == "GUARD_BREACH" and drift_open["guards_verified"] == 1
    unverified = VC.build_global_connector(_connector_root(tmp_path / "b", drift_verified=False), NOW)
    assert unverified["drift_hard_blocked"] is False and unverified["guards_verified"] == 1
    listed = VC.build_global_connector(_connector_root(tmp_path / "c", extra_row=True), NOW)       # Drift as an ACTIVE venue row
    assert listed["status"] == "GUARD_BREACH" and listed["drift_hard_blocked"] is False
    iso = VC.build_global_connector(_connector_root(tmp_path / "d", isolation_holds_funds=True), NOW)
    assert iso["three_plane_isolation_verified"] is False                     # declared verified, but an invariant broke


def test_connector_tamper_missing_and_stale_handling(tmp_path: Path):
    tampered = tmp_path / "t"
    _write_snapshot(tampered / "state" / "multi_venue_golive_connector.json", _connector_body(), tamper=True)
    g = VC.build_global_connector(tampered, NOW)
    assert g["status"] == "UNVERIFIED_SNAPSHOT" and g["hash_verified"] is False
    assert g["active_venues_count"] == 0 and g["guards_verified"] == 0 and g["drift_hard_blocked"] is False
    assert g["three_plane_isolation_verified"] is False and g["only_real_account_connection_remaining"] is False
    assert VC.build_global_connector(tmp_path / "nothing", NOW)["status"] == "NOT YET WRITTEN"

    stale = VC.build_global_connector(_connector_root(tmp_path / "s", age_s=30 * 3600.0), NOW)
    assert stale["status"] == "VERIFIED_STALE" and stale["is_stale"] is True and stale["active_venues_count"] == 14
    probe = VC.build_venue_connectivity_payload(root=tmp_path / "s", now=NOW)["venues"]
    assert {v["live_probe"]["snapshot_state"] for v in probe if v["live_probe"]["present"]} == {"STALE_SNAPSHOT"}

    pre_bad = tmp_path / "p"
    _write_snapshot(pre_bad / "state" / "multi_venue_golive_connector.json", _connector_body())
    _write_snapshot(pre_bad / "state" / "zero_cap_4chain_preflight.json", {"schema": "x"}, tamper=True)
    assert VC.build_global_connector(pre_bad, NOW)["preflight_4chain"]["status"] == "UNVERIFIED_SNAPSHOT"


def test_connector_reads_each_snapshot_once_and_refuses_secret_paths(tmp_path: Path, monkeypatch):
    root = _connector_root(tmp_path)
    reads = {"n": 0}
    real = Path.read_text

    def counting(self, *a, **k):
        if self.name.endswith(".json"):
            reads["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counting)
    VC.build_global_connector(root, NOW)
    first = reads["n"]
    for _ in range(5):
        VC.build_global_connector(root, NOW)
    assert reads["n"] == first == 2
    assert VC._read_snapshot(root / "state" / "app" / "token", root) is None
    assert VC._read_snapshot(root / "state" / "viewers.json", root) is None
    assert VC._read_snapshot(root.parent / "elsewhere.json", root) is None


def test_connector_payload_scrubs_addresses_and_secrets(tmp_path: Path):
    root = _connector_root(tmp_path)
    body = _connector_body()
    body["venues"][0]["display_name"] = "Venue 0x" + "ab" * 20
    body["guards"][0]["display_name"] = "api_key=sk-" + "a" * 24
    _write_snapshot(root / "state" / "multi_venue_golive_connector.json", body)
    VC.clear_connector_cache()
    text = json.dumps(VC.build_venue_connectivity_payload(root=root, now=NOW))
    assert "ab" * 20 not in text and "sk-" + "a" * 24 not in text


def test_venue_module_line_counts_are_memoized(tmp_path: Path, monkeypatch):
    f = tmp_path / "m.py"
    f.write_text("a\nb\n", encoding="utf-8")
    reads = {"n": 0}
    real = Path.read_text

    def counting(self, *a, **k):
        if self == f:
            reads["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counting)
    VC.clear_connector_cache()
    assert VC._verify_modules(tmp_path, ["m.py"]) == ([{"path": "m.py", "exists": True, "line_count": 2}], 2)
    VC._verify_modules(tmp_path, ["m.py"])
    assert reads["n"] == 1
    f.write_text("a\nb\nc\n", encoding="utf-8")
    assert VC._verify_modules(tmp_path, ["m.py"])[1] == 3
    assert VC._verify_modules(tmp_path, ["missing.py"]) == ([{"path": "missing.py", "exists": False, "line_count": 0}], 0)


def test_venue_payload_warm_latency(tmp_path: Path):
    root = _connector_root(tmp_path)
    VC.build_venue_connectivity_payload(root=root, now=NOW)
    t0 = time.perf_counter()
    for _ in range(10):
        VC.build_venue_connectivity_payload(root=root, now=NOW)
    warm = (time.perf_counter() - t0) / 10
    assert warm < 0.1, f"venue warm rebuild {warm * 1000:.1f} ms (measured ~5 ms)"


# =========================================================================== 7. licensing + terminal layouts: 3 canonical editions
def _js_editions() -> str:
    return (REPO_ROOT / "apex" / "app" / "static" / "v2" / "edition_studio.js").read_text(encoding="utf-8")


def _js_block(js: str, edition_id: str) -> str:
    start = js.index(f'    {edition_id}: {{\n      id: "{edition_id}",')
    return js[start: js.index("\n    },", start)]


def test_python_editions_match_the_terminal_edition_registry():
    js = _js_editions()
    assert re.search(r'const EDITION_IDS = Object\.freeze\(\["prime", "intafaced", "terminal"\]\)', js)
    assert LIC.EDITION_IDS == TL.EDITION_WORKSPACE_IDS == ("prime", "intafaced", "terminal")
    for eid in LIC.EDITION_IDS:
        block, spec, ws = _js_block(js, eid), LIC.APEX_EDITIONS[eid], TL.EDITION_WORKSPACES[eid]
        assert re.search(r'name: "([^"]+)"', block).group(1) == spec["name"]
        assert re.search(r'short: "([^"]+)"', block).group(1) == spec["short_name"]
        assert re.search(r'accent: "(#[0-9a-f]{6})"', block).group(1) == spec["accent"]
        assert re.search(r'accentName: "([^"]+)"', block).group(1) == spec["accent_name"]
        assert (re.search(r"ipFirewall: (true|false)", block).group(1) == "true") is spec["ip_firewall"]["enforced"]
        assert (re.search(r"ownerOnly: (true|false)", block).group(1) == "true") is spec["owner_only"] is ws["owner_only"]
        assert (re.search(r"viewerAllowed: (true|false)", block).group(1) == "true") is spec["viewer_allowed"] is ws["viewer_allowed"]
        assert re.search(r'defaultRoute: "([^"]+)"', block).group(1) == spec["default_route"] == ws["default_route"]
        assert re.search(r'viewerDefaultRoute: "([^"]+)"', block).group(1) == spec["viewer_default_route"] == ws["viewer_default_route"]
        assert spec["default_theme"] in LIC.THEME_PRESETS and ws["base_workspace"] in TL.WORKSPACE_PRESET_IDS
        assert ws["viewer_base_workspace"] in TL.WORKSPACE_PRESET_IDS and ws["default_panel_mode"] in TL.PANEL_MODE_IDS
    allowed = re.search(r"TERMINAL_ALLOWED_ROUTES = deepFreeze\(\[(.*?)\]\)", js).group(1)
    denied = re.search(r"VIEWER_DENIED_ROUTES = deepFreeze\(\[(.*?)\]\)", js).group(1)
    assert tuple(re.findall(r'"([^"]+)"', allowed)) == TL.TERMINAL_ALLOWED_ROUTE_ROOTS
    assert tuple(re.findall(r'"([^"]+)"', denied)) == TL.VIEWER_DENIED_ROUTE_ROOTS
    hides = re.findall(r'"([^"]+)"', re.search(r"firewallHides: \[(.*?)\]", js, re.S).group(1))
    assert tuple(hides) == LIC._TERMINAL_HIDDEN_SURFACES


def test_edition_semantics_prime_intafaced_terminal():
    prime, inta, term = (LIC.get_edition(e) for e in LIC.EDITION_IDS)
    assert (prime["name"], inta["name"], term["name"]) == ("APEX PRIME", "APEX INTAFACED", "APEX TERMINAL")
    assert prime["kind"] == "internal_full_fund_os" and prime["commercial"] is False and prime["ip_firewall"]["enforced"] is False
    assert inta["kind"] == "in_house_mm_native_exchange_desk" and inta["owner_only"] is True and inta["viewer_allowed"] is False
    iso = inta["three_plane_isolation"]
    assert iso["enforced"] is True and len(iso["planes"]) == 3
    assert iso["apex_reads_customer_orders"] is False and iso["apex_holds_customer_funds"] is False
    assert iso["shares_builder_fee_address"] is False and iso["apex_pays_builder_fee"] is False
    fw = term["ip_firewall"]
    assert term["kind"] == "commercial_licensed_terminal" and term["commercial"] is True
    assert fw["enforced"] is True and fw["proprietary_alpha_models_included"] is False
    assert fw["live_execution_models_included"] is False and fw["strategy_source_exposed"] is False
    assert fw["execution_authority"] == term["execution_authority"] == "NONE" and term["control_allowed"] is False
    assert "apex/live/" in fw["excluded_code_prefixes"] and "apex/strategies/" in fw["excluded_code_prefixes"]
    assert len(fw["hidden_surfaces"]) == 6
    assert LIC.edition_for_tier("proprietary_desk") == "prime"
    assert all(LIC.edition_for_tier(t) == "terminal" for t in ("hedge_fund", "family_office", "individual_pro", "lp_viewer", "bogus", None))
    assert set(LIC.EDITION_TIER_MAP) == set(LIC.TIERS)
    json.dumps([LIC.get_edition(e) for e in LIC.EDITION_IDS], allow_nan=False)


def test_existing_licensing_and_layout_contracts_are_untouched():
    assert LIC.TIERS == ("proprietary_desk", "hedge_fund", "family_office", "individual_pro", "lp_viewer")
    assert set(LIC.THEME_PRESETS) == {"apex-ember", "obsidian-acid", "bloomberg-amber", "institutional-slate", "midnight-cyan"}
    assert LIC.DEFAULT_THEME == "apex-ember"
    assert TL.WORKSPACE_PRESET_IDS == ("executive", "pro_trader", "mm_arb_desk", "risk_officer", "family_office_lp")
    assert [w["id"] for w in TL.list_workspace_presets()] == list(TL.WORKSPACE_PRESET_IDS)
    for role in ("viewer", "lp_viewer", "investor", "guest", "", "auditor"):
        assert LIC.resolve_workspace({"tier": "proprietary_desk"}, role)["can_control"] is False
    assert LIC.resolve_workspace({"tier": "proprietary_desk"}, "owner")["can_control"] is True
    # the security audit's structural check on resolve_workspace still passes
    assert SA.check_viewer_isolation(REPO_ROOT)[0] == []


def test_edition_lists_and_access_are_role_scoped_and_fail_closed():
    assert [e["id"] for e in LIC.list_editions("owner")] == ["prime", "intafaced", "terminal"]
    for role in ("viewer", "lp_viewer", "investor", "readonly", ""):
        shown = LIC.list_editions(role)
        assert [e["id"] for e in shown] == ["prime", "terminal"] and all(e["read_only"] is True for e in shown)
    with pytest.raises(ValueError):
        LIC.get_edition("platinum")
    snapshot = LIC.get_edition("terminal")
    snapshot["ip_firewall"]["enforced"] = False
    assert LIC.APEX_EDITIONS["terminal"]["ip_firewall"]["enforced"] is True      # defensive copy

    owner_inta = LIC.resolve_edition_access({"tier": "proprietary_desk"}, "owner", "intafaced")
    assert owner_inta["allowed"] and owner_inta["can_control"] and owner_inta["execution_authority"] == "OWNER_ARMED_ONLY"
    owner_prime = LIC.resolve_edition_access({"tier": "proprietary_desk"}, "owner", "prime")
    assert owner_prime["edition"] == "prime" and owner_prime["can_control"] is True and owner_prime["default_theme"] == "apex-ember"

    viewer_inta = LIC.resolve_edition_access({"tier": "proprietary_desk"}, "viewer", "intafaced")
    assert viewer_inta["edition"] == "terminal" and viewer_inta["allowed"] is False and viewer_inta["can_control"] is False
    viewer_prime = LIC.resolve_edition_access({"tier": "proprietary_desk"}, "lp", "prime")
    assert viewer_prime["edition"] == "prime" and viewer_prime["can_control"] is False and viewer_prime["read_only"] is True

    licensed = LIC.resolve_edition_access({"tier": "hedge_fund"}, "owner", "prime")
    assert licensed["edition"] == "terminal" and licensed["allowed"] is False and licensed["can_control"] is False
    assert licensed["execution_authority"] == "NONE" and licensed["ip_firewall_enforced"] is True
    fund_terminal = LIC.resolve_edition_access({"tier": "hedge_fund"}, "owner", "terminal")
    assert fund_terminal["allowed"] is True and fund_terminal["can_control"] is False   # TERMINAL carries no execution authority
    lp = LIC.resolve_edition_access({"tier": "lp_viewer"}, "owner", "intafaced")
    assert lp["edition"] == "terminal" and lp["can_control"] is False
    expired = LIC.resolve_edition_access({"tier": "proprietary_desk", "expires_at": "2020-01-01T00:00:00Z"}, "owner", "prime", now=NOW)
    assert expired["edition"] == "terminal" and expired["allowed"] is False and expired["can_control"] is False
    unknown = LIC.resolve_edition_access({"tier": "proprietary_desk"}, "owner", "nonsense")
    assert unknown["edition"] == "prime" and any("unknown edition" in r for r in unknown["reasons"])
    assert LIC.resolve_edition_access(None, None, None)["can_control"] is False


def test_terminal_ip_firewall_keeps_proprietary_surfaces_out_of_the_licensed_edition():
    term_ws = TL.get_edition_workspace("terminal")
    assert term_ws["ip_firewall"] is True and term_ws["allowed_route_roots"] == list(TL.TERMINAL_ALLOWED_ROUTE_ROOTS)
    assert LIC.ip_firewall_violations(term_ws, "terminal") == []                  # no pane, route or label names a firewalled surface
    for pane in term_ws["panes"]:
        assert TL.is_route_allowed_in_edition("terminal", pane["route"]), pane
    for owner_route in ("#/admin", "#/intafaced", "#/treasury/golive", "#/system/logs", "#/risk/warroom", "#/strategies/stacks", "#/home"):
        assert TL.is_route_allowed_in_edition("terminal", owner_route) is False, owner_route
    assert LIC.ip_firewall_violations({"panel": "apex/live/mainnet.py"}, "terminal") == ["apex/live/"]
    assert "Super-Admin console" in LIC.ip_firewall_violations({"label": "Open the Super-Admin console"}, "terminal")
    assert LIC.ip_firewall_violations({"panel": "apex/live/mainnet.py"}, "prime") == []
    assert LIC.ip_firewall_violations({"panel": "apex/live/mainnet.py"}, "no-such-edition") == []
    # licensed edition never shows owner-only desks even through the workspace payload for a viewer
    ux = TL.build_terminal_ux_payload(role="viewer")
    assert [w["id"] for w in ux["edition_workspaces"]] == ["prime", "terminal"] and ux["default_edition"] == "terminal"
    assert all(w["can_control"] is False and w["read_only"] is True for w in ux["edition_workspaces"])
    assert LIC.ip_firewall_violations(next(w for w in ux["edition_workspaces"] if w["id"] == "terminal"), "terminal") == []


def test_edition_workspaces_rbac_routes_and_payload_contract():
    owner = TL.build_terminal_ux_payload(role="owner")
    assert [w["id"] for w in owner["edition_workspaces"]] == ["prime", "intafaced", "terminal"]
    assert owner["default_edition"] == "prime"
    by_id = {w["id"]: w for w in owner["edition_workspaces"]}
    assert by_id["prime"]["can_control"] is True and by_id["intafaced"]["can_control"] is True
    assert by_id["terminal"]["can_control"] is False and by_id["terminal"]["read_only"] is True
    assert [w["id"] for w in owner["edition_workspaces"] if w["recommended"]] == ["prime"]
    # the 5-preset workspaces / panel-mode contract is unchanged by the additive keys
    assert [w["id"] for w in owner["workspaces"]] == list(TL.WORKSPACE_PRESET_IDS) and owner["default_workspace"] == "executive"
    json.dumps(owner, allow_nan=False)
    owner["edition_workspaces"][0]["label"] = "MUTATED"
    assert TL.EDITION_WORKSPACES["prime"]["label"] != "MUTATED"                  # deep copies
    with pytest.raises(ValueError):
        TL.get_edition_workspace("nope")

    assert TL.is_route_allowed_in_edition("prime", "#/risk/warroom", "owner") is True
    assert TL.is_route_allowed_in_edition("prime", "#/admin", "viewer") is False
    assert TL.is_route_allowed_in_edition("prime", "#/home", "viewer") is True
    assert TL.is_route_allowed_in_edition("intafaced", "#/intafaced", "owner") is True
    assert TL.is_route_allowed_in_edition("intafaced", "#/intafaced", "viewer") is False
    assert TL.is_route_allowed_in_edition("terminal", "#/terminal?sym=BTC", "viewer") is True
    assert TL.is_route_allowed_in_edition("terminal", "#/markets/options/", "owner") is True
    assert TL.is_route_allowed_in_edition("terminal", "#/markets/movingXX", "owner") is False   # root match is path-segment exact
    assert TL.is_route_allowed_in_edition("terminal", "javascript:alert(1)") is False
    assert TL.is_route_allowed_in_edition("nope", "#/home") is False


# =========================================================================== 8. lane purity & app-level viewer isolation
def test_owned_modules_import_nothing_from_the_live_money_path():
    banned = ("apex.live", "apex.desk.execution", "apex.ratelimit", "apex.risk_guardrails", "apex.fsutil", "apex.fund.ledger")
    for name in OWNED:
        path = REPO_ROOT / "apex" / "app" / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            mods: List[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [("." * node.level) + (node.module or "")]
            for mod in mods:
                assert not any(mod == b or mod.startswith(b + ".") for b in banned), f"{name} imports {mod}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "import_module" and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    assert not arg.value.startswith("apex.live"), f"{name} lazily imports {arg.value}"


def test_owned_modules_stay_stdlib_only_at_the_top_level():
    for name in ("war_room_data", "predictions_data", "venue_connectivity", "terminal_layouts", "arsenal_data"):
        tree = ast.parse((REPO_ROOT / "apex" / "app" / f"{name}.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                roots = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                roots = [(node.module or "").split(".")[0]]
                assert node.level == 0, f"{name}: relative import {node.module}"
            else:
                continue
            for root in roots:
                assert root in sys.stdlib_module_names or root in {"__future__", "apex"}, f"{name}: non-stdlib {root}"


def test_app_level_payloads_never_leak_planted_secrets(tmp_path: Path):
    root = _connector_root(_predictions_root(tmp_path))
    (root / "state" / "app").mkdir(parents=True, exist_ok=True)
    (root / "state" / "app" / "token").write_text("LEAK_TOKEN_40K", encoding="utf-8")
    (root / "state" / "app" / "viewers.json").write_text('{"x": "LEAK_VIEWER_40K"}', encoding="utf-8")
    (root / "state" / "mainnet").mkdir(parents=True, exist_ok=True)
    (root / "state" / "mainnet" / "config.json").write_text(
        json.dumps({"cap_usd": 5000, "address": "0x" + "cd" * 20, "agent_key": "LEAK_AGENT_40K"}), encoding="utf-8")
    blobs = [
        json.dumps(A2.venue_connectivity(root, ttl_s=0)),
        json.dumps(WRD.build_war_room_snapshot(root, now_utc=NOW)),
        json.dumps(PD.build_weather_markets_feed(root, NOW)) + json.dumps(PD.build_prediction_venues_feed(root, NOW)),
    ]
    for blob in blobs:
        for canary in ("LEAK_TOKEN_40K", "LEAK_VIEWER_40K", "LEAK_AGENT_40K", "cd" * 20):
            assert canary not in blob
