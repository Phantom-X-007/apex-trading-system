"""Wave 46-A: tomorrow launch orchestrator (Python manifest) + deploy/tomorrow_golive_launch.mjs (Node preflight).

Covers: every book family accounted for (source-derived registry), the fail-closed promotion gate, the 11-bot
Tokyo / EU-US fleet split, clean-CI (no state) and real-like fixture books, tamper detection on both seals, zero raw
floats / 0x addresses / host paths, Lane A import boundary, and the Node CLI never leaking an env value.
Set APEX_TOMORROW_REAL_STATE_DIR to a real `state/` directory to also run the real-local-state checks.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from apex import tomorrow_launch_orchestrator as T
from apex.tuesday_golive_preflight import audit_oms_switches_ast, build_offline_sample_snapshot

ROOT = Path(__file__).resolve().parents[1]
NOW_MS = int(datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
NODE = shutil.which("node")
MJS = ROOT / "deploy" / "tomorrow_golive_launch.mjs"

REAL_LIKE_BY_FAMILY = [
    {"bandit_scale": 1.75, "closed_count": 0, "family": "CROSS_VENUE_FUNDING_ARB", "funding_usd": "37231.87", "net_pnl_usd": "49738.48", "open_count": 45, "open_notional_usd": "802200.00", "promotion_status": "OUTPERFORMING"},
    {"bandit_scale": 1.75, "closed_count": 23, "family": "SOLANA_DEX_ATOMIC_ARB", "funding_usd": "0.00", "net_pnl_usd": "642.57", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "OUTPERFORMING"},
    {"bandit_scale": 1.35, "closed_count": 0, "family": "BUBBLEMAP_CLUSTER_ALPHA", "funding_usd": "0.00", "net_pnl_usd": "51.83", "open_count": 6, "open_notional_usd": "15451.63", "promotion_status": "POSITIVE_LIVE"},
    {"bandit_scale": 0.0, "closed_count": 6, "family": "LIQUIDATION_REBOUND", "funding_usd": "0.00", "net_pnl_usd": "-222.78", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "THROTTLED_BLEEDER"},
    {"bandit_scale": 1.0, "closed_count": 0, "family": "POLYMARKET_EVENT_ALPHA", "funding_usd": "0.00", "net_pnl_usd": "-21.60", "open_count": 6, "open_notional_usd": "18000.00", "promotion_status": "INCUBATING"},
    {"bandit_scale": 1.75, "closed_count": 4, "family": "HL_ORACLE_MARK_MEANREV", "funding_usd": "0.00", "net_pnl_usd": "162.14", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "OUTPERFORMING"},
    {"bandit_scale": 1.75, "closed_count": 2, "family": "FACTOR_RV_DISPERSION", "funding_usd": "0.00", "net_pnl_usd": "189.77", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "OUTPERFORMING"},
    {"bandit_scale": 1.0, "closed_count": 2, "family": "HYPEREVM_ATOMIC_FLASH_ARB", "funding_usd": "0.00", "net_pnl_usd": "5.52", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "POSITIVE_LIVE"},
    {"bandit_scale": 1.75, "closed_count": 2, "family": "OI_CROWDING_SQUEEZE", "funding_usd": "0.00", "net_pnl_usd": "166.75", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "OUTPERFORMING"},
    {"bandit_scale": 0.4, "closed_count": 1, "family": "HL_EXTREME_FUNDING_CARRY", "funding_usd": "1.28", "net_pnl_usd": "-157.19", "open_count": 0, "open_notional_usd": "0.00", "promotion_status": "INCUBATING"},
    {"bandit_scale": 1.35, "closed_count": 0, "family": "HL_SPOT_PERP_BASIS", "funding_usd": "0.00", "net_pnl_usd": "40.00", "open_count": 1, "open_notional_usd": "8000.00", "promotion_status": "POSITIVE_LIVE"},
]


def _seal_book(book: dict) -> dict:
    body = {k: v for k, v in book.items() if k != "book_sha256"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return {**body, "book_sha256": digest}


def _book(*, as_of: str = "2026-12-01T09:41:30Z", by_family=None, **over) -> dict:
    book = {
        "schema_version": "APEX_LIVE_EDGE_BOOK_V4", "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False,
        "as_of_utc": as_of, "started_utc": "2026-11-25T02:22:25Z", "starting_capital_usd": "200000.00",
        "nav_usd": "237456.86", "net_pnl_usd": "37456.86", "gross_notional_usd": "843651.63",
        "realized_pnl_usd": "-17272.59", "accrued_funding_usd": "45053.63", "unrealized_pnl_usd": "13180.36",
        "total_fees_usd": "3504.54", "extracted_profit_vault_usd": "3149.99", "exact_conservation_residual_usd": "0.00",
        "open_positions_count": 58, "closed_trades_count": 40, "fills_total": 443, "wins": 146, "losses": 90,
        "partial_harvests_count": 29, "active_families_count": 11, "ticks": 350, "return_pct": 18.73,
        "gross_leverage": 3.55, "win_rate_pct": 61.9,
        "by_family": copy.deepcopy(REAL_LIKE_BY_FAMILY if by_family is None else by_family),
        "open_positions": [], "closed_trades": [], "equity_curve": [],
    }
    book.update(over)
    return _seal_book(book)


def _write(path: Path, payload, *, raw: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _state(tmp_path: Path, book: dict | None = None, *, raw: str | None = None) -> Path:
    sdir = tmp_path / "state"
    sdir.mkdir(parents=True, exist_ok=True)
    if book is not None or raw is not None:
        _write(sdir / "paper" / "live_edge_book" / "book_state.json", book, raw=raw)
    return sdir


def _fam(manifest: dict, fid: str) -> dict:
    return next(f for f in manifest["twenty_family_launch_book"]["families"] if f["family_id"] == fid)


def _walk(obj, path="$"):
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def _assert_privacy_clean(manifest: dict, *forbidden: str) -> None:
    text = json.dumps(manifest, sort_keys=True)
    floats = [p for p, v in _walk(manifest) if isinstance(v, float)]
    assert floats == [], floats[:5]
    assert not re.search(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])", text)
    assert not re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]", text), "drive-letter host path leaked"
    for marker in ("/Users/", "/home/", "\\\\Users"):
        assert marker not in text
    for item in forbidden:
        assert item not in text


@pytest.fixture(scope="module")
def clean_manifest(tmp_path_factory):
    return T.build_tomorrow_launch_manifest(ROOT, tmp_path_factory.mktemp("clean") / "state", now_ms=NOW_MS)


@pytest.fixture()
def fixture_manifest(tmp_path):
    sdir = _state(tmp_path, _book())
    return T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS), sdir


# ---------------------------------------------------------------------------------------------------------------------
# Lane A boundary & registry completeness
# ---------------------------------------------------------------------------------------------------------------------
def test_lane_a_invariants_and_no_live_imports():
    assert T.LIVE_ORDER_CAPABLE is False and T.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and T.PAPER_SHADOW_ONLY is True
    tree = ast.parse((ROOT / "apex" / "tomorrow_launch_orchestrator.py").read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    forbidden = ("apex.live", "apex.carry_exec", "apex.desk.execution", "apex.fund.ledger", "ccxt", "requests",
                 "socket", "urllib", "web3", "eth_account")
    assert not [m for m in modules if m.startswith(forbidden)], modules
    src = (ROOT / "apex" / "tomorrow_launch_orchestrator.py").read_text(encoding="utf-8")
    assert "os.environ" not in src and "getenv" not in src  # env vars appear by name only


def test_family_registry_matches_book_and_router_source():
    trader = (ROOT / "apex" / "fund" / "live_edge_paper_trader.py").read_text(encoding="utf-8")
    router = (ROOT / "apex" / "fund" / "multi_venue_router.py").read_text(encoding="utf-8")
    vectors = set(re.findall(r'"vector":\s*"([A-Z0-9_]+)"', trader)) | set(re.findall(r'vector="([A-Z0-9_]+)"', router))
    tradable = vectors - set(T.ROUTER_ONLY_FAMILIES)
    assert tradable == set(T.FAMILY_IDS), sorted(tradable ^ set(T.FAMILY_IDS))
    assert len(T.FAMILY_IDS) == len(set(T.FAMILY_IDS)) == 22
    assert set(T.ROUTER_ONLY_FAMILIES) <= vectors
    for fam in T.FAMILY_REGISTRY:
        assert fam["launch_tier"] in T.VALID_TIERS
        assert fam["collateral_model"] in T.VALID_COLLATERAL_MODELS
        assert fam["required_owner_unblocks"] and fam["honest_risk_disclosure"]
    rails = {f["family_id"]: f["live_execution_rail"] for f in T.FAMILY_REGISTRY}
    assert rails["CROSS_VENUE_FUNDING_ARB"] == "apex/carry_exec/"
    assert rails["SOLANA_DEX_ATOMIC_ARB"] == "sol_jito_bot/"
    assert rails["HYPEREVM_ATOMIC_FLASH_ARB"] == "mev_bot/"
    assert rails["BUBBLEMAP_CLUSTER_ALPHA"] == "meme_jito_bot/"
    assert rails["OI_CROWDING_SQUEEZE"] == "apex/live/hl_core_exec.py + apex/live/stack_exec.py"
    for rel in ("apex/carry_exec", "sol_jito_bot", "mev_bot", "meme_jito_bot", "apex/live/hl_core_exec.py",
                "apex/live/stack_exec.py"):
        assert (ROOT / rel).exists(), rel


# ---------------------------------------------------------------------------------------------------------------------
# Promotion gate
# ---------------------------------------------------------------------------------------------------------------------
def _gate(fid="OI_CROWDING_SQUEEZE", net="166.75", bandit="1.75", open_c=0, closed_c=2, funding="0",
          evidence=T.EVIDENCE_LIVE, collateral=T.COLLATERAL_HL_UNIFIED):
    return T.classify_family_for_live_launch(
        fid, net_pnl_usd=None if net is None else Decimal(net), bandit_scale=None if bandit is None else Decimal(bandit),
        open_count=open_c, closed_count=closed_c, funding_usd=Decimal(funding), evidence_state=evidence,
        collateral_model=collateral)


@pytest.mark.parametrize("kwargs, expected", [
    ({}, (T.VERDICT_READY_ON_ACCOUNT, "POSITIVE_REALIZED_LIVE_PAPER_EVIDENCE")),
    ({"collateral": T.COLLATERAL_FLASHLOAN}, (T.VERDICT_READY_ZERO_COLLATERAL, "POSITIVE_REALIZED_LIVE_PAPER_EVIDENCE")),
    ({"closed_c": 0, "open_c": 3, "funding": "50"}, (T.VERDICT_READY_ON_ACCOUNT, "POSITIVE_REALIZED_LIVE_PAPER_EVIDENCE")),
    ({"fid": "LIQUIDATION_REBOUND", "net": "999", "bandit": "1.75"}, (T.VERDICT_BLOCKED, "STICKY_OBSERVED_BLEEDER")),
    ({"fid": "LIQUIDATION_REBOUND", "evidence": T.EVIDENCE_ABSENT}, (T.VERDICT_BLOCKED, "STICKY_OBSERVED_BLEEDER")),
    ({"bandit": "0.00"}, (T.VERDICT_BLOCKED, "THROTTLED_BLEEDER_BANDIT_ZERO_OR_NET_LE_MINUS_200")),
    ({"net": "-200.00"}, (T.VERDICT_BLOCKED, "THROTTLED_BLEEDER_BANDIT_ZERO_OR_NET_LE_MINUS_200")),
    ({"net": "-199.99"}, (T.VERDICT_INCUBATING, "NEGATIVE_OR_THROTTLED")),
    ({"bandit": "0.40"}, (T.VERDICT_INCUBATING, "NEGATIVE_OR_THROTTLED")),
    ({"fid": "POLYMARKET_EVENT_ALPHA", "net": "5000"}, (T.VERDICT_INCUBATING, "PINNED_INCUBATING_UNVERIFIED")),
    ({"fid": "HL_EXTREME_FUNDING_CARRY", "net": "5000"}, (T.VERDICT_INCUBATING, "PINNED_INCUBATING_UNVERIFIED")),
    ({"fid": "HL_EXTREME_FUNDING_CARRY", "net": "-157.19", "bandit": "0.40"}, (T.VERDICT_INCUBATING, "PINNED_INCUBATING_UNVERIFIED")),
    ({"evidence": T.EVIDENCE_STALE}, (T.VERDICT_INCUBATING, "NO_FRESH_LIVE_PAPER_EVIDENCE_STALE")),
    ({"evidence": T.EVIDENCE_INVALID}, (T.VERDICT_INCUBATING, "NO_FRESH_LIVE_PAPER_EVIDENCE_INVALID")),
    ({"net": None}, (T.VERDICT_INCUBATING, "NON_FINITE_OR_INVALID_TELEMETRY")),
    ({"bandit": None}, (T.VERDICT_INCUBATING, "NON_FINITE_OR_INVALID_TELEMETRY")),
    ({"closed_c": 0, "open_c": 0}, (T.VERDICT_INCUBATING, "IDLE_NO_LIVE_ACTIVITY")),
    ({"net": "0"}, (T.VERDICT_INCUBATING, "FLAT_NO_EDGE")),
    ({"closed_c": 1, "open_c": 6, "funding": "49.99"}, (T.VERDICT_INCUBATING, "UNREALIZED_ONLY_THIN_EVIDENCE")),
])
def test_promotion_gate_cases(kwargs, expected):
    assert _gate(**kwargs) == expected


def test_pinned_family_that_becomes_a_bleeder_is_blocked_never_promoted():
    for fid in T.PINNED_INCUBATING:
        verdict, _ = _gate(fid=fid, net="-250", bandit="0.00")
        assert verdict == T.VERDICT_BLOCKED
        assert _gate(fid=fid, net="1e6", bandit="1.75", closed_c=500)[0] == T.VERDICT_INCUBATING


# ---------------------------------------------------------------------------------------------------------------------
# Clean CI (no state) and real-like fixture books
# ---------------------------------------------------------------------------------------------------------------------
def test_clean_ci_without_state_is_complete_and_fail_closed(clean_manifest):
    m = clean_manifest
    assert T.verify_tomorrow_launch_manifest(m)
    book = m["twenty_family_launch_book"]
    assert book["family_count"] == 22 == len(book["families"]) and book["legacy_label_family_count"] == 20
    assert [f["family_id"] for f in book["families"]] == list(T.FAMILY_IDS)
    assert book["book"]["evidence_state"] == T.EVIDENCE_ABSENT
    for fam in book["families"]:
        expected = T.VERDICT_BLOCKED if fam["family_id"] == "LIQUIDATION_REBOUND" else T.VERDICT_INCUBATING
        assert fam["promotion_verdict"] == expected, fam["family_id"]
        assert fam["day1_risk_cap_usd"] == "0.00" and fam["live_today"] is False
        assert fam["live_paper_metrics"]["evidence_state"] == T.EVIDENCE_ABSENT
    s = m["summary"]
    assert s["auto_blocked_bleeder_count"] == 1 and s["incubating_shadow_only_count"] == 21
    assert s["zero_collateral_launch_ready_count"] == 0 and s["on_account_launch_ready_count"] == 0
    assert s["profitable_family_count"] == 0 and s["sum_family_day1_risk_caps_usd"] == "0.00"
    for feed in m["zero_collateral_launch_fleet"]["paper_telemetry"].values():
        assert feed["state"] == T.EVIDENCE_ABSENT
    assert m["core_funded_mainnet_track"]["tuesday_golive"]["state"] == T.EVIDENCE_ABSENT
    _assert_privacy_clean(m)


def test_deterministic_for_fixed_inputs(tmp_path):
    sdir = _state(tmp_path, _book())
    a = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    b = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    assert a == b and a["snapshot_sha256"] == b["snapshot_sha256"]
    assert T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS + 1)["snapshot_sha256"] != a["snapshot_sha256"]


def test_real_like_fixture_classifies_every_family(fixture_manifest):
    m, sdir = fixture_manifest
    assert T.verify_tomorrow_launch_manifest(m)
    v = {f["family_id"]: f["promotion_verdict"] for f in m["twenty_family_launch_book"]["families"]}
    assert len(v) == 22
    assert v["LIQUIDATION_REBOUND"] == T.VERDICT_BLOCKED
    assert v["POLYMARKET_EVENT_ALPHA"] == T.VERDICT_INCUBATING
    assert v["HL_EXTREME_FUNDING_CARRY"] == T.VERDICT_INCUBATING
    assert v["HYPEREVM_ATOMIC_FLASH_ARB"] == v["SOLANA_DEX_ATOMIC_ARB"] == T.VERDICT_READY_ZERO_COLLATERAL
    for fid in ("CROSS_VENUE_FUNDING_ARB", "HL_ORACLE_MARK_MEANREV", "FACTOR_RV_DISPERSION", "OI_CROWDING_SQUEEZE"):
        assert v[fid] == T.VERDICT_READY_ON_ACCOUNT, fid
    for fid in ("BUBBLEMAP_CLUSTER_ALPHA", "HL_SPOT_PERP_BASIS"):
        assert v[fid] == T.VERDICT_INCUBATING and _fam(m, fid)["promotion_reason"] == "UNREALIZED_ONLY_THIN_EVIDENCE"
    idle = _fam(m, "MOMENTUM_BREAKOUT")
    assert idle["promotion_reason"] == "IDLE_NO_LIVE_ACTIVITY"
    assert idle["live_paper_metrics"]["book_promotion_status"] == "IDLE_NOT_IN_BOOK"

    lr = _fam(m, "LIQUIDATION_REBOUND")
    assert lr["live_paper_metrics"]["bandit_scale"] == "0.00" and lr["live_paper_metrics"]["net_pnl_usd"] == "-222.78"
    assert lr["day1_risk_cap_usd"] == "0.00" and lr["sticky_block_reason"]

    xarb = _fam(m, "CROSS_VENUE_FUNDING_ARB")
    assert xarb["launch_tier"] == T.TIER_CROSS_VENUE_DELTA_NEUTRAL and xarb["collateral_model"] == T.COLLATERAL_SPLIT_VENUE
    assert xarb["day1_risk_cap_usd"] == "5000.00"
    limits = xarb["paper_vs_live_limits"]
    assert limits["paper_open_legs"] == "45" and limits["paper_gross_notional_usd"] == "802200.00"
    assert limits["paper_capital_usd"] == "200000.00" and limits["live_per_venue_margin_cap_pct"] == "80.00"
    assert limits["live_margin_defense_states"] == ["GREEN", "AMBER", "RED", "BLACK"]
    assert limits["live_hl_funding_emergency_stop_pct_per_hour"] == "0.40"
    assert "45 open legs" in xarb["honest_risk_disclosure"] and "<= 80%" in xarb["honest_risk_disclosure"]
    assert xarb["profit_extraction_policy"]["cash_vault_sweep_pct"] == "30"

    assert _fam(m, "HL_ORACLE_MARK_MEANREV")["day1_risk_cap_usd"] == "900.00"
    assert _fam(m, "OI_CROWDING_SQUEEZE")["day1_risk_cap_usd"] == "1050.00"
    assert _fam(m, "HYPEREVM_ATOMIC_FLASH_ARB")["day1_risk_cap_usd"] == "100.00"
    directional = _fam(m, "OI_CROWDING_SQUEEZE")["profit_extraction_policy"]
    assert directional["partial_harvest"].startswith("50%") and "Chandelier" in directional["trail"]

    s = m["summary"]
    assert s["verdict_counts"] == {T.VERDICT_READY_ZERO_COLLATERAL: 2, T.VERDICT_READY_ON_ACCOUNT: 4,
                                   T.VERDICT_INCUBATING: 15, T.VERDICT_BLOCKED: 1}
    assert s["profitable_family_count"] == 8 and s["auto_blocked_bleeder_count"] == 1
    assert s["owner_armable_after_soak_families"] == ["HYPEREVM_ATOMIC_FLASH_ARB"]
    assert s["sum_family_day1_risk_caps_usd"] == "8150.00"
    assert all(f["live_today"] is False for f in m["twenty_family_launch_book"]["families"])
    _assert_privacy_clean(m, str(sdir), sdir.as_posix())


def test_unregistered_book_family_is_disclosed_not_dropped(tmp_path):
    rows = REAL_LIKE_BY_FAMILY + [{"bandit_scale": 1.75, "closed_count": 9, "family": "BRAND_NEW_FAMILY",
                                   "funding_usd": "0.00", "net_pnl_usd": "900.00", "open_count": 0,
                                   "open_notional_usd": "0.00", "promotion_status": "OUTPERFORMING"}]
    m = T.build_tomorrow_launch_manifest(ROOT, _state(tmp_path, _book(by_family=rows)), now_ms=NOW_MS)
    book = m["twenty_family_launch_book"]
    assert book["family_count"] == 22
    assert book["unregistered_book_families"] == [{"family_id": "BRAND_NEW_FAMILY", "promotion_verdict": T.VERDICT_INCUBATING,
                                                   "promotion_reason": "UNREGISTERED_FAMILY_NEEDS_REVIEW"}]
    assert T.verify_tomorrow_launch_manifest(m)


@pytest.mark.parametrize("mutate, expected_state", [
    (lambda b: {**b, "by_family": [dict(r, net_pnl_usd="99999.00") if r["family"] == "LIQUIDATION_REBOUND" else r
                                   for r in b["by_family"]]}, T.EVIDENCE_INVALID),  # tampered after sealing
    (lambda b: _seal_book({**b, "live_order_capable": True}), T.EVIDENCE_INVALID),
    (lambda b: _seal_book({**b, "execution_mode": "LIVE"}), T.EVIDENCE_INVALID),
    (lambda b: _seal_book({**b, "exact_conservation_residual_usd": "0.01"}), T.EVIDENCE_INVALID),
    (lambda b: _seal_book({**b, "as_of_utc": "2026-12-01T03:00:00Z"}), T.EVIDENCE_STALE),
    (lambda b: _seal_book({**b, "as_of_utc": "2026-12-01T11:00:00Z"}), T.EVIDENCE_FUTURE),
    (lambda b: _seal_book({**b, "nav_usd": "NaN"}), T.EVIDENCE_INVALID),
])
def test_bad_books_never_promote(tmp_path, mutate, expected_state):
    m = T.build_tomorrow_launch_manifest(ROOT, _state(tmp_path, mutate(_book())), now_ms=NOW_MS)
    assert m["twenty_family_launch_book"]["book"]["evidence_state"] == expected_state
    verdicts = [f["promotion_verdict"] for f in m["twenty_family_launch_book"]["families"]]
    assert not set(verdicts) & T.LAUNCH_READY_VERDICTS
    assert len(verdicts) == 22 and T.verify_tomorrow_launch_manifest(m)


@pytest.mark.parametrize("raw", [
    '{"by_family": [], "nav_usd": NaN}',
    '{"live_order_capable": false, "live_order_capable": false}',
    "not json",
])
def test_malformed_book_json_is_invalid(tmp_path, raw):
    m = T.build_tomorrow_launch_manifest(ROOT, _state(tmp_path, raw=raw), now_ms=NOW_MS)
    assert m["twenty_family_launch_book"]["book"]["evidence_state"] == T.EVIDENCE_INVALID
    assert m["summary"]["zero_collateral_launch_ready_count"] == 0


def test_non_finite_family_metric_fails_closed(tmp_path):
    rows = [dict(r, bandit_scale="inf") if r["family"] == "OI_CROWDING_SQUEEZE" else r for r in REAL_LIKE_BY_FAMILY]
    m = T.build_tomorrow_launch_manifest(ROOT, _state(tmp_path, _book(by_family=rows)), now_ms=NOW_MS)
    fam = _fam(m, "OI_CROWDING_SQUEEZE")
    assert fam["promotion_verdict"] == T.VERDICT_INCUBATING
    assert fam["promotion_reason"] == "NON_FINITE_OR_INVALID_TELEMETRY"
    assert fam["live_paper_metrics"]["metrics_finite"] is False


# ---------------------------------------------------------------------------------------------------------------------
# Zero-collateral fleet
# ---------------------------------------------------------------------------------------------------------------------
def test_fleet_split_tokyo_vs_eu_us(clean_manifest):
    fleet = clean_manifest["zero_collateral_launch_fleet"]
    assert fleet["bot_count"] == 11
    by_host = {}
    for bot in fleet["bots"]:
        by_host.setdefault(bot["vps_host"], []).append(bot["bot_id"])
        assert bot["entry_present"] is True, bot["bot_id"]
        assert bot["default_armed_all_zero"] is True, bot["bot_id"]
        assert bot["supervisor_entry_matches"] is True, bot["bot_id"]
        assert bot["rollout_phase"] in T.VALID_PHASES
        assert bot["required_rpc_env"] and all(re.fullmatch(r"[A-Z0-9_]+", n) for n in bot["required_rpc_env"])
    assert sorted(by_host[T.EU_US]) == ["meme_jito_bot", "sol_jito_bot"]
    assert len(by_host[T.TOKYO]) == 9 and "mev_bot" in by_host[T.TOKYO]
    phases = {b["bot_id"]: b["rollout_phase"] for b in fleet["bots"]}
    assert phases["mev_bot"] == T.PHASE_DAY1 and phases["sol_jito_bot"] == T.PHASE_SOLANA
    assert phases["stablecoin_depeg_bot"] == T.PHASE_WATCHDOG and phases["sui_mev_bot"] == T.PHASE_EXPANSION
    assert [b["bot_id"] for b in fleet["bots"] if b["live_path_in_this_build"] == T.LIVE_PATH_SEALED] == ["mev_bot"]
    hosts = {h["host_id"]: h for h in fleet["hosts"]}
    assert hosts[T.TOKYO]["day1_supervisor_command"] == (
        "APEX_FLEET_ONLY=mev_bot,pga_gas_optimizer,hypercore_evm_arb node deploy/fleet_supervisor.mjs --run")
    assert hosts[T.EU_US]["day1_supervisor_command"] == (
        "APEX_FLEET_ONLY=sol_jito_bot,meme_jito_bot node deploy/fleet_supervisor.mjs --run")
    assert hosts[T.TOKYO]["budget"]["tier0_all_in_usd_min"] == "171.00"
    assert hosts[T.TOKYO]["budget"]["tier0_all_in_usd_max"] == "211.00"
    assert fleet["supervisor"]["fleet_matches_registry"] is True
    ks = fleet["kill_switch"]
    assert ks["verdict"] == "KILL_SWITCH_VERIFIED" and ks["telegram_halt_all_covers_all_11_bots"] is True
    assert ks["global_halt_path"] == "state/paper/GLOBAL_HALT" and ks["global_halt_present_now"] is False


def test_launch_lock_verified_18_of_18(clean_manifest):
    lock = clean_manifest["zero_collateral_launch_fleet"]["launch_lock"]
    assert lock["status"] == "VERIFIED" and lock["locked_file_count"] == 18 == lock["checked_files"]
    assert lock["bytecode_sha256_pinned"] is True
    assert lock["compiled_artifact"] in ("MISSING", "VERIFIED")


def test_paper_telemetry_feeds_are_allowlisted(tmp_path):
    sdir = _state(tmp_path)
    _write(sdir / "paper" / "hyperlend_keeper" / "latest.json", {
        "live_order_capable": False, "as_of_utc": "2026-12-01T09:50:00Z", "engine_role": "secret free text 0x" + "a" * 40,
        "counts": {"cached_borrowers_total": 522, "at_risk_hf_le_125": 3, "liquidatable_now": 0,
                   "total_monitored_debt_usd": 3183035.62}})
    _write(sdir / "paper" / "onchain_mev" / "latest.json", {"live_order_capable": True, "as_of_utc": "2026-12-01T09:50:00Z"})
    m = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    tel = m["zero_collateral_launch_fleet"]["paper_telemetry"]
    assert tel["hyperlend_keeper"]["state"] == "FRESH"
    assert tel["hyperlend_keeper"]["metrics"] == {"at_risk_hf_le_125": "3", "cached_borrowers_total": "522",
                                                 "liquidatable_now": "0", "total_monitored_debt_usd": "3183035.62"}
    assert tel["onchain_mev"]["state"] == T.EVIDENCE_INVALID
    assert tel["sol_jito_bot"]["state"] == T.EVIDENCE_ABSENT
    _assert_privacy_clean(m)


# ---------------------------------------------------------------------------------------------------------------------
# Core funded mainnet track, expansion and sequence
# ---------------------------------------------------------------------------------------------------------------------
def test_core_track_switches_runners_and_armed_file(tmp_path):
    sdir = _state(tmp_path, _book())
    _write(sdir / "tuesday_golive.json", build_offline_sample_snapshot())
    _write(sdir / "mainnet" / "config.json", {"runner": "stack_core", "cap_usd": 30000.0, "exch_stops": True,
                                              "max_dd": 0.1, "max_day": 0.03})
    (sdir / "testnet").mkdir(parents=True)
    (sdir / "testnet" / "runner.txt").write_text("stack_omni\n", encoding="utf-8")
    m = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    core = m["core_funded_mainnet_track"]
    assert core["tuesday_golive"]["seal_verified"] is True and core["tuesday_golive"]["state"] == "PRESENT"
    audit = audit_oms_switches_ast(ROOT / "apex" / "live" / "oms_switches.py")
    oms = core["oms_switches"]
    assert oms["total_found"] == 21
    assert oms["all_21_currently_false"] is (not any(audit["switches"].values()))
    assert [d["switch"] for d in oms["dr_required_switches"]] == list(T.DR_REQUIRED_SWITCHES)
    assert len(T.DR_REQUIRED_SWITCHES) == 12 and set(T.DR_REQUIRED_SWITCHES) <= set(audit["switches"])
    runners = core["runners"]
    assert runners["alignment"] == "MISALIGNED_OWNER_DECISION_REQUIRED"
    assert "stack_core" in runners["mainnet_runners_allowed"] and runners["stack_omni_in_mainnet_runners"] is False
    assert core["mainnet_config"] == {"cap_usd": "30000.00", "exch_stops": True}
    assert [s["cap_usd"] for s in core["capital_ladder"]] == ["30000.00", "60000.00", "100000.00"]
    assert core["weekend_fade"]["step_1_pct"] == "25"
    assert core["arm_mainnet_owner_checklist"][-1].startswith("Owner types ARM MAINNET $30,000")
    assert m["summary"]["disarm_evidence"]["mainnet_armed_file_absent"] is True
    # The OMS switches arm nothing: since the owner's 2026-12-01 launch posture (19 of 21 ON) they are no disarm evidence, and the real
    # repo's posture still reads disarmed while ARMED is absent (it used to read NOT disarmed the moment any switch was ON)
    assert "oms_switches_all_21_false" not in m["summary"]["disarm_evidence"]
    assert oms["launch_posture_match"] is True and oms["all_21_currently_false"] is False
    assert m["summary"]["all_live_paths_currently_disarmed"] is True
    # The switch sign-off is done (#424): the owner checklist says so, and no family lists it as an unblock any more
    assert any(i.startswith("Done: the 12 DR-required OMS switches ship ON") for i in core["arm_mainnet_owner_checklist"])
    assert not any("DR-required switches" in u for f in m["twenty_family_launch_book"]["families"] for u in f["required_owner_unblocks"])

    (sdir / "mainnet" / "ARMED").write_text("x", encoding="utf-8")
    armed = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    assert armed["core_funded_mainnet_track"]["mainnet_armed_file_present"] is True
    assert armed["summary"]["all_live_paths_currently_disarmed"] is False  # honest, never hidden
    assert T.verify_tomorrow_launch_manifest(armed)

    tampered = build_offline_sample_snapshot()
    tampered["overall_verdict"] = "GO"
    _write(sdir / "tuesday_golive.json", tampered)
    bad = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    assert bad["core_funded_mainnet_track"]["tuesday_golive"]["state"] == T.EVIDENCE_INVALID


def test_expansion_and_launch_sequence(clean_manifest):
    exp = clean_manifest["multi_venue_and_demo_expansion"]
    assert exp["mt5_demo"]["ea_present"] is True and re.fullmatch(r"[0-9a-f]{64}", exp["mt5_demo"]["ea_sha256_lf"])
    assert exp["mt5_demo"]["mode"] == "DEMO_TESTER_ONLY_NEVER_LIVE"
    assert exp["mt5_demo"]["router_only_sleeve"]["family_id"] == "MACRO_GOLD_SUPERATR"
    assert all(item["present"] for item in exp["deribit_rates_and_catbond"] + exp["prediction_weather"])
    seq = clean_manifest["launch_sequence_checklist"]
    assert [s["t_offset_h"] for s in seq] == [0, 2, 4, 6, 24]
    assert [s["step_id"] for s in seq] == ["T0_ZERO_CAP_TOKYO", "T2_ZERO_CAP_SOLANA_EU_US", "T4_CROSS_VENUE_FUNDING_ARB",
                                           "T6_HL_NATIVE_AND_CORE_MAINNET", "T24_MT5_DEMO_AND_MULTICHAIN"]
    assert all(s["requires_owner_approval"] is True for s in seq)


# ---------------------------------------------------------------------------------------------------------------------
# Snapshot seal & tamper detection
# ---------------------------------------------------------------------------------------------------------------------
def _reseal(m: dict) -> dict:
    body = {k: v for k, v in m.items() if k != "snapshot_sha256"}
    return {**body, "snapshot_sha256": T._sha256(body)}


def test_tamper_detection(fixture_manifest):
    m, _ = fixture_manifest
    assert T.verify_tomorrow_launch_manifest(m)
    edits = []

    t = copy.deepcopy(m)
    t["summary"]["profitable_family_count"] = 99
    edits.append(t)  # any byte change breaks the hash

    t = copy.deepcopy(m)
    lr = _fam(t, "LIQUIDATION_REBOUND")
    lr["promotion_verdict"] = T.VERDICT_READY_ON_ACCOUNT
    edits.append(_reseal(t))  # re-sealed but semantically promotes a sticky bleeder

    t = copy.deepcopy(m)
    _fam(t, "POLYMARKET_EVENT_ALPHA")["promotion_verdict"] = T.VERDICT_READY_ON_ACCOUNT
    edits.append(_reseal(t))

    t = copy.deepcopy(m)
    _fam(t, "MOMENTUM_BREAKOUT")["day1_risk_cap_usd"] = "1000.00"
    edits.append(_reseal(t))

    for key, value in (("live_order_capable", True), ("execution_mode", "LIVE"), ("paper_shadow_only", False)):
        t = copy.deepcopy(m)
        t[key] = value
        edits.append(_reseal(t))

    t = copy.deepcopy(m)
    t["summary"]["sum_family_day1_risk_caps_usd"] = 8150.0
    edits.append(_reseal(t))  # raw float

    t = copy.deepcopy(m)
    t["summary"]["day1_caps_note"] = "owner 0x" + "b" * 40
    edits.append(_reseal(t))

    t = copy.deepcopy(m)
    t["summary"]["day1_caps_note"] = "C:\\Users\\someone\\state"
    edits.append(_reseal(t))

    t = copy.deepcopy(m)
    t["summary"]["all_live_paths_currently_disarmed"] = not t["summary"]["all_live_paths_currently_disarmed"]
    edits.append(_reseal(t))

    t = copy.deepcopy(m)
    t["twenty_family_launch_book"]["families"].pop()
    edits.append(_reseal(t))  # partial family list

    for i, edited in enumerate(edits):
        assert T.verify_tomorrow_launch_manifest(edited) is False, i
    assert T.verify_tomorrow_launch_manifest(None) is False
    assert T.verify_tomorrow_launch_manifest({}) is False


# ---------------------------------------------------------------------------------------------------------------------
# Python CLI
# ---------------------------------------------------------------------------------------------------------------------
def _py(*args, cwd=ROOT):
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED")}
    return subprocess.run([sys.executable, "-m", "apex.tomorrow_launch_orchestrator", *args], cwd=cwd,
                          capture_output=True, text=True, timeout=120, env=env)


def test_python_cli_json_and_out(tmp_path):
    sdir = _state(tmp_path, _book())
    proc = _py("--json", "--state-dir", str(sdir), "--now-ms", str(NOW_MS))
    assert proc.returncode == 0, proc.stderr
    m = json.loads(proc.stdout)
    assert T.verify_tomorrow_launch_manifest(m) and m["schema"] == T.SCHEMA
    assert m["summary"]["family_count"] == 22
    assert str(sdir) not in proc.stdout

    out = tmp_path / "out" / "tomorrow_launch_manifest.json"
    proc = _py("--out", str(out), "--state-dir", str(sdir), "--now-ms", str(NOW_MS))
    assert proc.returncode == 0, proc.stderr
    assert "families: 22" in proc.stdout
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written == m and b"\r\n" not in out.read_bytes()

    refused = _py("--out", str(tmp_path / "state" / "mainnet" / "x.json"), "--state-dir", str(sdir))
    assert refused.returncode == 2 and not (tmp_path / "state" / "mainnet" / "x.json").exists()


# ---------------------------------------------------------------------------------------------------------------------
# Real local state (optional)
# ---------------------------------------------------------------------------------------------------------------------
def _real_state_dir() -> Path | None:
    for cand in (os.environ.get("APEX_TOMORROW_REAL_STATE_DIR"), str(ROOT / "state")):
        if cand and (Path(cand) / "paper" / "live_edge_book" / "book_state.json").is_file():
            return Path(cand)
    return None


@pytest.mark.skipif(_real_state_dir() is None, reason="no real local state/paper/live_edge_book/book_state.json")
def test_real_local_state_manifest():
    sdir = _real_state_dir()
    m = T.build_tomorrow_launch_manifest(ROOT, sdir)
    assert T.verify_tomorrow_launch_manifest(m)
    fams = m["twenty_family_launch_book"]["families"]
    assert len(fams) == 22
    v = {f["family_id"]: f for f in fams}
    assert v["LIQUIDATION_REBOUND"]["promotion_verdict"] == T.VERDICT_BLOCKED
    for fid in T.PINNED_INCUBATING:
        assert v[fid]["promotion_verdict"] in (T.VERDICT_INCUBATING, T.VERDICT_BLOCKED)
    for fam in fams:
        pm = fam["live_paper_metrics"]
        if fam["promotion_verdict"] in T.LAUNCH_READY_VERDICTS:
            assert Decimal(pm["net_pnl_usd"]) > 0 and Decimal(pm["bandit_scale"]) >= 1
        if Decimal(pm["bandit_scale"]) == 0 and pm["evidence_state"] == T.EVIDENCE_LIVE:
            assert fam["promotion_verdict"] == T.VERDICT_BLOCKED
    _assert_privacy_clean(m, str(sdir))


# ---------------------------------------------------------------------------------------------------------------------
# Node preflight CLI
# ---------------------------------------------------------------------------------------------------------------------
def _node_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("ARMED")}
    for name in ("APEX_HYPEREVM_RPC_URLS", "SOL_RPC_PRIMARY_URL", "APEX_TELEGRAM_BOT_TOKEN"):
        env.pop(name, None)
    env.update(extra or {})
    return env


def _node(*args, env=None):
    return subprocess.run([NODE, str(MJS), *args], cwd=ROOT, capture_output=True, text=True, timeout=120,
                          env=env if env is not None else _node_env())


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_node_check_and_dry_run_manifest_never_leaks_env_values():
    check = subprocess.run([NODE, "--check", str(MJS)], capture_output=True, text=True, timeout=60)
    assert check.returncode == 0, check.stderr
    dummies = {
        "APEX_HYPEREVM_RPC_URLS": f"https://dummy-{secrets.token_hex(12)}.invalid/{secrets.token_hex(16)}",
        "SOL_RPC_PRIMARY_URL": f"https://sol-{secrets.token_hex(12)}.invalid/?api-key={secrets.token_hex(16)}",
        "APEX_TELEGRAM_BOT_TOKEN": f"{secrets.randbelow(10**9)}:{secrets.token_urlsafe(24)}",
    }
    proc = _node("--dry-run-manifest", "--json", env=_node_env(dummies))
    assert proc.returncode == 0, proc.stderr
    for value in dummies.values():
        assert value not in proc.stdout and value not in proc.stderr
    m = json.loads(proc.stdout)
    assert m["schema"] == "apex.tomorrow_golive_launch.dry_run.v1" and m["live_order_capable"] is False
    assert m["ok"] is True and m["violations"] == [] and m["verdict"].startswith("SAFE_DISARMED")
    assert m["launch_lock"]["status"] == "VERIFIED" and m["launch_lock"]["checked_files"] == 18
    assert m["launch_lock"]["bytecode_sha256_pinned"] is True
    assert m["supervisor"]["fleet_matches"] is True and m["all_default_armed_flags_zero"] is True
    statuses = {e["name"]: e["status"] for b in m["bots"] for e in b["required_rpc_env"]}
    assert statuses["APEX_HYPEREVM_RPC_URLS"] == "SET" and statuses["SOL_RPC_PRIMARY_URL"] == "SET"
    tg = {e["name"]: e["status"] for e in m["kill_switch"]["telegram_env"]}
    assert tg["APEX_TELEGRAM_BOT_TOKEN"] == "SET"
    assert m["kill_switch"]["telegram_halt_all_supported"] is True
    assert all(state == "UNSET" for b in m["bots"] for state in b["shell_arm_state"].values())

    text = _node("--dry-run-manifest", "--host", "tokyo", env=_node_env(dummies))
    assert text.returncode == 0, text.stderr
    for value in dummies.values():
        assert value not in text.stdout and value not in text.stderr


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_node_manifest_mirrors_python_fleet(clean_manifest):
    m = json.loads(_node("--dry-run-manifest", "--json").stdout)
    py_bots = {b["bot_id"]: b for b in clean_manifest["zero_collateral_launch_fleet"]["bots"]}
    assert [b["bot_id"] for b in m["bots"]] == list(T.FLEET_BOT_IDS)
    for bot in m["bots"]:
        py = py_bots[bot["bot_id"]]
        assert bot["vps_host"] == py["vps_host"] and bot["rollout_phase"] == py["rollout_phase"]
        assert bot["entry"] == py["entry"] and bot["live_armed_key"] == py["live_armed_key"]
        assert [e["name"] for e in bot["required_rpc_env"]] == py["required_rpc_env"]
        assert bot["live_path_in_this_build"] == py["live_path_in_this_build"]
        assert bot["default_armed_flags"] == py["default_armed_flags"]
    py_hosts = {h["host_id"]: h for h in clean_manifest["zero_collateral_launch_fleet"]["hosts"]}
    for host in m["hosts"]:
        for key in ("preflight_command", "plan_command", "day1_supervisor_command", "full_host_dry_run_command"):
            assert host[key] == py_hosts[host["host_id"]][key], key

    solana = json.loads(_node("--dry-run-manifest", "--json", "--host", "eu-us").stdout)
    assert [b["bot_id"] for b in solana["bots"]] == ["sol_jito_bot", "meme_jito_bot"]
    assert [h["host_id"] for h in solana["hosts"]] == ["EU_US_VPS_2"]


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_node_refuses_armed_shell_and_bad_args_without_echoing():
    armed = _node("--dry-run-manifest", "--json", env=_node_env({"APEX_MEV_LIVE_ARMED": "1"}))
    assert armed.returncode == 1
    m = json.loads(armed.stdout)
    assert m["ok"] is False and m["verdict"] == "BLOCKED"
    assert "SHELL_ARMED_FLAG_NONZERO:APEX_MEV_LIVE_ARMED" in m["violations"]

    fleet_armed = _node("--dry-run-manifest", "--json", env=_node_env({"APEX_FLEET_LIVE_ARMED": "1"}))
    assert fleet_armed.returncode == 1
    assert "SHELL_ARMED_FLAG_NONZERO:APEX_FLEET_LIVE_ARMED" in json.loads(fleet_armed.stdout)["violations"]

    secret = f"sk-{secrets.token_hex(16)}"
    bad = _node("--dry-run-manifest", secret)
    assert bad.returncode == 2 and secret not in bad.stdout and secret not in bad.stderr
    assert _node().returncode == 2
    assert _node("--dry-run-manifest", "--host", "mars").returncode == 2
