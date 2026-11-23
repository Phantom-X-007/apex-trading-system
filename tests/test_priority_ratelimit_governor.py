"""Institutional test suite for APEX Wave 16A Engine #1: Priority-Tiered Reduction-First API Rate-Limit Governor.

Covers:
1. Crash-burst 10x P3 flood + 429 storm + 7-crisis liquidation flatten wave proof
   (Unprotected FIFO starvation > 40% vs PriorityRateLimitGovernor 100.0% P0 & >= 99% P1).
2. Hard non-preemptible 4-tier partitioning (P0 >= 35%, P1 >= 25%, P2 headroom-only,
   P3 immediate shed on >= 60% util / 429 / crash_mode) across both IP weight & action lanes.
3. Risk-reduction escalation (`is_risk_reducing=True`) + anti-spoofing guard on P3.
4. Adaptive exponential 429 backoff with staged P2 -> P3 recovery while keeping P0 & P1 alive.
5. Fail-closed validation (non-monotonic clock, NaN, Inf, bool, negative weight, unknown venue)
   with atomic zero-mutation guarantees.
6. Execution boundary (`EXECUTION_MODE="PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE=False`,
   `live=True` -> `PermissionError`), pure stdlib AST audit (zero ambient clock / network / disk I/O),
   strict RFC-8259 `allow_nan=False` JSON, tamper-evident SHA-256 digests, and deterministic replay equality.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
import sys

import pytest

from apex.desk.priority_ratelimit_governor import (
    EXECUTION_MODE,
    LIVE_ORDER_AUTHORITY,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SEVEN_CRISIS_WAVES,
    VENUE_RATE_PROFILES,
    PermitStatus,
    PriorityRateLimitGovernor,
    PriorityTier,
    UnknownVenueError,
    VenueRateProfile,
    assert_no_secrets,
    build_ratelimit_governor_summary,
    get_venue_rate_profile,
    hl_exchange_weight,
    hl_info_weight,
    hl_items_weight,
    live_order_capable,
    simulate_crash_burst_starvation_stress,
    strict_json_dumps,
    verify_telemetry_digest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "desk" / "priority_ratelimit_governor.py"

REQUIRED_SEVEN_CRISIS_IDS = frozenset({
    "black_thursday_2020",
    "may_2021_liquidation_crash",
    "luna_ust_contagion_2022",
    "ftx_venue_insolvency_2022",
    "usdc_depeg_2023",
    "yen_carry_shock_2024",
    "hl_adl_cascade_2025",
})


# ---------------------------------------------------------------------------
# 1. Execution Safety Boundary & live=True PermissionError
# ---------------------------------------------------------------------------

def test_execution_boundary_constants() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert LIVE_ORDER_AUTHORITY is False


def test_live_true_fails_closed_with_permission_error() -> None:
    with pytest.raises(PermissionError):
        PriorityRateLimitGovernor(live=True)

    gov = PriorityRateLimitGovernor()
    assert gov.execution_mode == "PAPER_SHADOW_ONLY"
    assert gov.live_order_capable is False

    with pytest.raises(PermissionError):
        gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, 1000, live=True)

    with pytest.raises(PermissionError):
        gov.record_429("hyperliquid", 1000, live=True)

    with pytest.raises(PermissionError):
        gov.set_crash_mode("hyperliquid", True, 1000, live=True)

    with pytest.raises(PermissionError):
        simulate_crash_burst_starvation_stress(live=True)

    with pytest.raises(PermissionError):
        build_ratelimit_governor_summary(live=True)

    with pytest.raises(PermissionError):
        VenueRateProfile(
            venue="testvenue",
            label="Test Venue",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("500"),
            live_order_capable=True,
        )

    # Non-bool live argument fails closed with ValueError.
    with pytest.raises(ValueError):
        PriorityRateLimitGovernor(live=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, 1000, live="no")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Pure Python Stdlib AST Audit (Zero Clock / Network / Disk I/O / Signing)
# ---------------------------------------------------------------------------

def test_pure_stdlib_ast_zero_ambient_clock_network_disk_io() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    forbidden_modules = {
        "time",
        "datetime",
        "os",
        "pathlib",
        "io",
        "socket",
        "urllib",
        "http",
        "requests",
        "httpx",
        "aiohttp",
        "subprocess",
        "shutil",
        "tempfile",
        "random",
        "secrets",
        "ssl",
        "ftplib",
        "smtplib",
        "threading",
        "multiprocessing",
        "asyncio",
        "pickle",
        "marshal",
        "yaml",
        "numpy",
        "pandas",
        "scipy",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
        "keyring",
    }
    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                imported_roots.add(root)
                assert root not in forbidden_modules, f"Forbidden import: {alias.name}"
                if stdlib_names:
                    assert root in stdlib_names, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "Relative imports not expected in standalone pure stdlib module"
            assert node.module is not None
            root = node.module.split(".")[0]
            imported_roots.add(root)
            assert not node.module.startswith("apex.live"), f"Forbidden apex.live import: {node.module}"
            assert root not in forbidden_modules, f"Forbidden import-from: {node.module}"
            if stdlib_names:
                assert root in stdlib_names, f"Non-stdlib import-from: {node.module}"

    assert imported_roots, "Expected stdlib imports"

    forbidden_builtin_calls = {"open", "eval", "exec", "compile", "__import__", "input", "print"}
    forbidden_attr_calls = {"now", "utcnow", "today", "monotonic", "perf_counter", "sleep", "system", "popen"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_builtin_calls, (
                    f"Forbidden call {node.func.id}() at line {node.lineno}"
                )
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attr_calls, (
                    f"Forbidden attribute call .{node.func.attr}() at line {node.lineno}"
                )


def test_secret_field_guard_rejects_nested_secrets() -> None:
    assert_no_secrets({"venue": "hyperliquid", "utilization": 0.42})
    with pytest.raises(ValueError):
        assert_no_secrets({"nested": {"api_secret": "redacted"}})
    with pytest.raises(ValueError):
        assert_no_secrets({"items": [{"privateKey": "redacted"}]})
    with pytest.raises(ValueError):
        assert_no_secrets({"mnemonic": "redacted"})


# ---------------------------------------------------------------------------
# 3. Venue Rate-Limit Profiles & Honest Verification Provenance
# ---------------------------------------------------------------------------

def test_venue_rate_profiles_coverage_and_honest_provenance() -> None:
    expected_venues = {"hyperliquid", "binance", "bybit", "okx", "deribit", "intafaced"}
    assert set(VENUE_RATE_PROFILES.keys()) == expected_venues

    hl = get_venue_rate_profile("HyperLiquid")
    assert hl.venue == "hyperliquid"
    assert hl.window_ms == 60_000
    assert hl.capacity_weight == Decimal("1200")
    assert hl.address_action_budget == Decimal("600")
    assert hl.p0_weight_floor == Decimal("420")
    assert hl.p1_weight_floor == Decimal("300")
    assert hl.protected_weight_floor == Decimal("720")
    assert hl.shared_headroom_weight == Decimal("480")
    assert hl.quota_verified is True
    assert hl.address_quota_verified is False
    assert hl.live_order_capable is False

    for non_hl in ("binance", "bybit", "okx", "deribit", "intafaced"):
        prof = get_venue_rate_profile(non_hl)
        assert prof.quota_verified is False, f"{non_hl} operational quota must be marked unverified"
        assert prof.address_quota_verified is False
        assert prof.order_path == "none"
        assert prof.live_order_capable is False
        assert prof.p0_reserve_frac >= Decimal("0.35")
        assert prof.p1_reserve_frac >= Decimal("0.25")
        assert prof.p3_shed_utilization <= Decimal("0.60")


def test_venue_profile_rejects_weakened_reserve_invariants() -> None:
    with pytest.raises(ValueError):
        VenueRateProfile(
            venue="badp0",
            label="Bad P0",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("500"),
            p0_reserve_frac=Decimal("0.34"),
        )
    with pytest.raises(ValueError):
        VenueRateProfile(
            venue="badp1",
            label="Bad P1",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("500"),
            p1_reserve_frac=Decimal("0.24"),
        )
    with pytest.raises(ValueError):
        VenueRateProfile(
            venue="badsum",
            label="Bad Sum",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("500"),
            p0_reserve_frac=Decimal("0.60"),
            p1_reserve_frac=Decimal("0.40"),
        )
    with pytest.raises(ValueError):
        VenueRateProfile(
            venue="badp3",
            label="Bad P3 Shed",
            window_ms=60_000,
            capacity_weight=Decimal("1000"),
            address_action_budget=Decimal("500"),
            p3_shed_utilization=Decimal("0.61"),
        )


def test_hl_pure_weight_helpers_match_published_rules() -> None:
    assert hl_info_weight("l2Book") == 2
    assert hl_info_weight("clearinghouseState") == 2
    assert hl_info_weight("orderStatus") == 2
    assert hl_info_weight("userRole") == 60
    assert hl_info_weight("candleSnapshot") == 20
    assert hl_items_weight("candleSnapshot", 61) == 2
    assert hl_items_weight("userFills", 40) == 2
    assert hl_items_weight("unknownType", 100) == 0
    assert hl_exchange_weight(1) == 1
    assert hl_exchange_weight(40) == 2
    assert hl_exchange_weight(80) == 3


# ---------------------------------------------------------------------------
# 4. Hard Non-Preemptible 4-Tier Partitioning & Risk-Reduction Guarantees
# ---------------------------------------------------------------------------

def test_p3_flood_cannot_encroach_on_p0_or_p1_hard_reserves() -> None:
    gov = PriorityRateLimitGovernor()
    t = 10_000

    # Hyperliquid: capacity=1200, P0 floor=420 (35%), P1 floor=300 (25%), shared=480 (40%).
    # 24 requests * 20 weight = 480 exactly.
    for i in range(24):
        dec = gov.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 20, t + i)
        assert dec.allowed is True
        assert dec.status == PermitStatus.GRANTED

    # The 25th P3 request MUST be shed immediately to protect P0+P1 60% reserve.
    shed = gov.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 20, t + 100)
    assert shed.allowed is False
    assert shed.status == PermitStatus.DENIED
    assert "RESERVE_PROTECTED" in shed.reason

    # P2 is ALSO denied because remaining headroom above P0+P1 (720) is 0.
    p2_blocked = gov.request_permit("hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 1, t + 101)
    assert p2_blocked.allowed is False
    assert "RESERVE_HEADROOM" in p2_blocked.reason

    # Now P0 uses its FULL 420 (35%) floor -> 100% granted without overdraft!
    for i in range(42):
        p0_dec = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, t + 200 + i)
        assert p0_dec.allowed is True
        assert p0_dec.status == PermitStatus.GRANTED
        assert p0_dec.overdraft_used is False

    # And P1 STILL gets its FULL 300 (25%) floor -> 100% granted!
    for i in range(30):
        p1_dec = gov.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 10, t + 300 + i)
        assert p1_dec.allowed is True
        assert p1_dec.status == PermitStatus.GRANTED

    snap = gov.venue_snapshot("hyperliquid", t + 400)
    assert snap["active_weight"] == 1200.0
    assert snap["utilization_ratio"] == 1.0
    assert snap["p0_unused_weight_floor"] == 0.0
    assert snap["p1_unused_weight_floor"] == 0.0


def test_p1_cannot_starve_p0_35pct_floor() -> None:
    gov = PriorityRateLimitGovernor()
    t = 50_000

    # With zero P2/P3 usage, P1 can consume up to 1200 - 420 = 780 (65%), never entering P0's 420.
    dec_ok = gov.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 780, t)
    assert dec_ok.allowed is True

    # Even 1 extra weight for P1 would cross into P0's 420 floor -> denied!
    dec_deny = gov.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 1, t + 1)
    assert dec_deny.allowed is False
    assert "P0_RESERVE_PROTECTED" in dec_deny.reason

    # P0's entire 420 floor remains 100% available without overdraft!
    p0_dec = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 420, t + 2)
    assert p0_dec.allowed is True
    assert p0_dec.status == PermitStatus.GRANTED
    assert p0_dec.overdraft_used is False


def test_p3_shed_immediately_on_utilization_ge_60pct_429_and_crash_mode() -> None:
    # 1. Utilization >= 60% trigger
    gov_u = PriorityRateLimitGovernor()
    assert gov_u.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 420, 1000).allowed
    assert gov_u.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 300, 1001).allowed
    # Utilization is exactly 720 / 1200 = 0.60
    p3_u = gov_u.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 1, 1002)
    assert p3_u.allowed is False
    assert "UTILIZATION_GE_60PCT" in p3_u.reason

    # 2. Crash mode trigger (even on completely empty bucket!)
    gov_c = PriorityRateLimitGovernor()
    tr = gov_c.set_crash_mode("hyperliquid", True, 2000)
    assert tr["crash_mode"] is True
    assert tr["crash_mode_transitions"] == 1
    p3_c = gov_c.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 1, 2001)
    assert p3_c.allowed is False
    assert p3_c.reason == "P3_SHED_CRASH_MODE"
    p2_c = gov_c.request_permit("hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 1, 2002)
    assert p2_c.allowed is False
    assert p2_c.reason == "P2_BLOCKED_CRASH_MODE"
    # P0 and P1 remain completely unblocked in crash_mode!
    assert gov_c.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, 2003).allowed is True
    assert gov_c.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 10, 2004).allowed is True

    # 3. 429 backoff trigger + staged recovery (P2 clears before P3)
    gov_b = PriorityRateLimitGovernor()
    bo1 = gov_b.record_429("hyperliquid", 10_000)
    assert bo1.consecutive_429s == 1
    assert bo1.p2_cooldown_ms == 2_000
    assert bo1.p3_cooldown_ms == 4_000
    assert bo1.p0_remains_alive is True
    assert bo1.p1_remains_alive is True

    # Second consecutive 429 doubles backoff exponentially (4s P2 / 8s P3).
    bo2 = gov_b.record_429("hyperliquid", 10_500)
    assert bo2.consecutive_429s == 2
    assert bo2.p2_cooldown_ms == 4_000
    assert bo2.p3_cooldown_ms == 8_000

    # Mid-cooldown: P2 & P3 denied; P0 & P1 alive!
    assert gov_b.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 2, 12_000).reason == "P3_SHED_429_BACKOFF"
    assert gov_b.request_permit("hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 2, 12_001).reason == "P2_BLOCKED_429_COOLDOWN"
    assert gov_b.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, 12_002).allowed is True
    assert gov_b.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 10, 12_003).allowed is True

    # Staged recovery: at 14_500 (P2 cooldown expired), P2 succeeds while P3 stays shed until 18_500!
    assert gov_b.request_permit("hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 2, 14_500).allowed is True
    assert gov_b.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 2, 14_501).allowed is False

    # Full recovery at 18_500: P3 succeeds and consecutive_429s resets to 0.
    assert gov_b.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 2, 18_500).allowed is True
    assert gov_b.venue_snapshot("hyperliquid", 18_501)["consecutive_429s"] == 0


def test_risk_reducing_escalation_and_p3_anti_spoofing_guard() -> None:
    gov = PriorityRateLimitGovernor()
    gov.set_crash_mode("hyperliquid", True, 1_000)
    gov.record_429("hyperliquid", 1_001, retry_after_ms=10_000)

    # Normal P2 open is blocked during crash_mode + 429.
    blocked = gov.request_permit(
        "hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 5, 1_002, is_risk_reducing=False
    )
    assert blocked.allowed is False

    # Risk-reducing P2 close auto-escalates to P0_KILL_REDUCE and succeeds!
    escalated = gov.request_permit(
        "hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 5, 1_003, is_risk_reducing=True
    )
    assert escalated.allowed is True
    assert escalated.requested_priority == PriorityTier.P2_OPEN_REBALANCE
    assert escalated.effective_priority == PriorityTier.P0_KILL_REDUCE
    assert escalated.escalated_for_risk_reduction is True
    assert escalated.is_risk_reducing is True

    # Read-only P3 research poll claiming is_risk_reducing=True MUST fail closed!
    seq_before = gov.event_seq
    hash_before = gov.chain_hash_sha256
    with pytest.raises(ValueError, match="P3_RESEARCH_POLL"):
        gov.request_permit(
            "hyperliquid", PriorityTier.P3_RESEARCH_POLL, 5, 1_004, is_risk_reducing=True
        )
    assert gov.event_seq == seq_before
    assert gov.chain_hash_sha256 == hash_before


def test_p0_emergency_overdraft_and_dual_lane_action_atomicity() -> None:
    gov = PriorityRateLimitGovernor()
    t = 100_000

    # Fill 100% of Hyperliquid weight capacity (1200).
    assert gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1200, t).allowed is True

    # Emergency P0 flatten still succeeds via bounded emergency overdraft!
    od = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 100, t + 1)
    assert od.allowed is True
    assert od.status == PermitStatus.GRANTED_EMERGENCY_OVERDRAFT
    assert od.overdraft_used is True

    # Lower tiers (including P1) are blocked while in P0 overdraft debt.
    p1_debt = gov.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 1, t + 2)
    assert p1_debt.allowed is False
    assert "OVERDRAFT_DEBT" in p1_debt.reason

    # Runaway single P0 request exceeding capacity + overdraft cap fails closed.
    runaway = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 5000, t + 3)
    assert runaway.allowed is False
    assert "OVERDRAFT_CAP_EXCEEDED" in runaway.reason

    # Advance full window (60_000 ms): debt expires completely back to 0.
    snap_clear = gov.venue_snapshot("hyperliquid", t + 60_010)
    assert snap_clear["active_weight"] == 0.0
    assert snap_clear["utilization_ratio"] == 0.0

    # Dual-lane atomicity: exhaust P2 action headroom (40% of 600 = 240 actions) with tiny weight.
    ok_act = gov.request_permit(
        "hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 10, t + 60_020, action_units=240
    )
    assert ok_act.allowed is True

    # Next P2 call with weight=50 and action_units=1 fails on ACTION lane -> weight MUST NOT leak!
    w_before = gov.venue_snapshot("hyperliquid", t + 60_021)["active_weight"]
    deny_act = gov.request_permit(
        "hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 50, t + 60_022, action_units=1
    )
    assert deny_act.allowed is False
    assert "ACTION" in deny_act.reason
    assert gov.venue_snapshot("hyperliquid", t + 60_023)["active_weight"] == w_before


# ---------------------------------------------------------------------------
# 5. Fail-Closed Input & Non-Monotonic Clock Validation (Atomic Zero-Mutation)
# ---------------------------------------------------------------------------

def test_fail_closed_invalid_clocks_weights_and_unknown_venues() -> None:
    gov = PriorityRateLimitGovernor()
    first = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, 50_000)
    assert first.allowed is True
    seq_snap = gov.event_seq
    hash_snap = gov.chain_hash_sha256

    # Non-monotonic clock rejected on every method with zero state mutation.
    with pytest.raises(ValueError, match="non-monotonic"):
        gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, 49_999)
    with pytest.raises(ValueError, match="non-monotonic"):
        gov.record_429("hyperliquid", 49_999)
    with pytest.raises(ValueError, match="non-monotonic"):
        gov.set_crash_mode("hyperliquid", True, 49_999)
    with pytest.raises(ValueError, match="non-monotonic"):
        gov.venue_snapshot("hyperliquid", 49_999)
    with pytest.raises(ValueError, match="non-monotonic"):
        gov.telemetry_snapshot(49_999)

    # Bad clock types / negative / NaN / bool
    for bad_ts in (-1, True, False, float("nan"), float("inf"), 50_000.5, None, "50000"):
        with pytest.raises(ValueError):
            gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, bad_ts)  # type: ignore[arg-type]

    # Bad weights: 0, negative, NaN, Inf, bool, string, None
    for bad_w in (
        0,
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("0"),
        Decimal("-3"),
        True,
        False,
        "10",
        None,
    ):
        with pytest.raises(ValueError):
            gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, bad_w, 50_001)  # type: ignore[arg-type]

    # Bad action_units
    for bad_a in (-1, True, False, 1.5, float("nan")):
        with pytest.raises(ValueError):
            gov.request_permit(
                "hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, 50_001, action_units=bad_a  # type: ignore[arg-type]
            )

    # Bad retry_after_ms
    for bad_r in (-10, True, float("nan"), 1.5):
        with pytest.raises(ValueError):
            gov.record_429("hyperliquid", 50_001, retry_after_ms=bad_r)  # type: ignore[arg-type]

    # Unknown venue fails closed as UnknownVenueError (subclass of ValueError and KeyError)
    for bad_v in ("ftx", "unknown_dex", "", "   ", None):
        with pytest.raises(UnknownVenueError):
            gov.request_permit(bad_v, PriorityTier.P0_KILL_REDUCE, 1, 50_001)  # type: ignore[arg-type]
        with pytest.raises((ValueError, KeyError)):
            get_venue_rate_profile(bad_v)  # type: ignore[arg-type]

    # Bad priority tier and non-bool flags
    with pytest.raises(ValueError):
        gov.request_permit("hyperliquid", "P9_UNKNOWN", 1, 50_001)
    with pytest.raises(ValueError):
        gov.set_crash_mode("hyperliquid", "true", 50_001)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, 50_001, is_risk_reducing=1)  # type: ignore[arg-type]

    # Atomic zero-mutation invariant: none of the failed calls mutated the chain or counters!
    assert gov.event_seq == seq_snap
    assert gov.chain_hash_sha256 == hash_snap


# ---------------------------------------------------------------------------
# 6. Crash-Burst 10x P3 Flood + 429 Storm + 7-Crisis Liquidation Stress Proof
# ---------------------------------------------------------------------------

def test_crash_burst_starvation_stress_proves_100pct_p0_and_clean_shedding() -> None:
    report = simulate_crash_burst_starvation_stress(
        venue="hyperliquid",
        p3_flood_multiplier=10,
        include_429_storm=True,
    )

    assert report["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert report["live_order_capable"] is False
    assert report["is_live_data"] is False
    assert report["live_claims"] is False

    # All 7 mandatory crypto crises covered
    assert len(SEVEN_CRISIS_WAVES) == 7
    assert report["parameters"]["crisis_count"] == 7
    assert set(report["parameters"]["crises"]) == REQUIRED_SEVEN_CRISIS_IDS
    assert len(report["per_crisis_breakdown"]) == 7

    # Counterfactual unprotected FIFO suffers > 40% starvation of P0 & P1
    fifo = report["unprotected_fifo"]
    assert fifo["p0_starvation_rate"] > 0.40
    assert fifo["p1_starvation_rate"] > 0.40
    assert fifo["p0_p1_combined_starvation_rate"] > 0.40

    # PriorityRateLimitGovernor achieves 100.0% P0 & >= 99% P1 while cleanly shedding P3 & P2
    gov = report["priority_governor"]
    assert gov["p0_requested"] > 0
    assert gov["p0_granted"] == gov["p0_requested"]
    assert gov["p0_denied"] == 0
    assert gov["p0_success_rate"] == 1.0
    assert gov["p1_requested"] > 0
    assert gov["p1_success_rate"] >= 0.99
    assert gov["p3_shed_rate"] >= 0.50
    assert gov["p2_shed_rate"] >= 0.50
    assert gov["total_429_events"] >= 20

    assert report["assertions"]["passed"] is True
    assert len(report["replay_sha256"]) == 64


@pytest.mark.parametrize("venue", ["hyperliquid", "binance", "bybit", "okx", "deribit", "intafaced"])
def test_crash_burst_stress_passes_across_all_six_venues(venue: str) -> None:
    report = simulate_crash_burst_starvation_stress(
        venue=venue,
        p3_flood_multiplier=10,
        include_429_storm=True,
    )
    assert report["assertions"]["passed"] is True, f"{venue} failed stress assertions: {report['assertions']}"
    assert report["priority_governor"]["p0_success_rate"] == 1.0
    assert report["priority_governor"]["p1_success_rate"] >= 0.99
    assert report["unprotected_fifo"]["p0_p1_combined_starvation_rate"] > 0.40


# ---------------------------------------------------------------------------
# 7. Tamper-Evident Digest, Strict RFC-8259 JSON & Deterministic Replay Equality
# ---------------------------------------------------------------------------

def test_tamper_evident_telemetry_digest_and_deterministic_replay() -> None:
    gov = PriorityRateLimitGovernor()
    gov.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 20, 1000)
    gov.record_429("hyperliquid", 2000)
    gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, 2001, action_units=1)

    snap = gov.telemetry_snapshot(2005)
    assert verify_telemetry_digest(snap) is True
    assert gov.telemetry_digest(2005) == snap["telemetry_sha256"]
    assert len(snap["telemetry_sha256"]) == 64
    assert len(snap["chain_hash_sha256"]) == 64

    # Mutating ANY telemetry field MUST invalidate the tamper-evident digest!
    tampered = json.loads(strict_json_dumps(snap))
    tampered["venues"]["hyperliquid"]["total_429s"] = 0
    assert verify_telemetry_digest(tampered) is False

    # Deterministic replay equality across independent runs
    s1 = build_ratelimit_governor_summary(venue="hyperliquid", p3_flood_multiplier=10, start_ms=1_700_000_000_000)
    s2 = build_ratelimit_governor_summary(venue="hyperliquid", p3_flood_multiplier=10, start_ms=1_700_000_000_000)

    raw1 = json.dumps(s1, sort_keys=True, allow_nan=False)
    raw2 = json.dumps(s2, sort_keys=True, allow_nan=False)
    assert raw1 == raw2
    assert s1["summary_sha256"] == s2["summary_sha256"]
    assert s1["stress_benchmark"]["replay_sha256"] == s2["stress_benchmark"]["replay_sha256"]
    assert s1["stress_benchmark"]["priority_governor"]["chain_hash_sha256"] == (
        s2["stress_benchmark"]["priority_governor"]["chain_hash_sha256"]
    )
    assert "NaN" not in raw1
    assert "Infinity" not in raw1
    assert "-0.0" not in raw1
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert set(s1["venue_profiles"].keys()) == set(VENUE_RATE_PROFILES.keys())


# ---------------------------------------------------------------------------
# 8. Wave 16 Adversarial Audit Regression Probes (Finding #1)
# ---------------------------------------------------------------------------

def test_regression_finding1_p3_never_encroaches_on_p0_emergency_headroom() -> None:
    """Finding #1 (HIGH): Exact Hyperliquid 480-weight P3 + 1,920-weight P0 + 1-weight P0 probe.

    Lower tiers (P2/P3) can ONLY draw from `(effective_envelope - reserved_p0_p1_budget)`
    (= 2,400 - 1,920 = 480 weight / 1,200 - 960 = 240 actions on Hyperliquid).
    P0's explicit emergency budget (1,920 when P1 is idle; 1,620 when P1 uses its full 300 floor)
    is strictly independent of P3 usage AND total window load stays capped at the 2,400 envelope.
    """
    t = 1_700_000_000_000

    # Branch A: saturate lower-tier P3 slice with 480 weight, then run P0(1920) + P0(1)
    gov_with_p3 = PriorityRateLimitGovernor()
    snap_init = gov_with_p3.venue_snapshot("hyperliquid", t)
    assert snap_init["effective_weight_envelope"] == 2400.0
    assert snap_init["reserved_p0_p1_weight_budget"] == 1920.0
    assert snap_init["p0_remaining_weight_headroom"] == 1920.0
    assert snap_init["p0_remaining_action_headroom"] == 960.0
    assert snap_init["p1_remaining_weight_headroom"] == 780.0
    assert snap_init["p1_remaining_action_headroom"] == 390.0

    d_p3 = gov_with_p3.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 480, t)
    assert d_p3.allowed is True
    # P3 consuming its full 480 lower-tier slice MUST leave P0's 1,920 headroom completely untouched
    # and P1's full 300 reserved floor intact!
    assert d_p3.p0_remaining_weight_headroom == 1920.0
    assert d_p3.p1_remaining_weight_headroom == 300.0

    d_p0_1920 = gov_with_p3.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1920, t + 1)
    assert d_p0_1920.allowed is True
    assert d_p0_1920.status == PermitStatus.GRANTED_EMERGENCY_OVERDRAFT
    assert d_p0_1920.p0_remaining_weight_headroom == 0.0
    assert d_p0_1920.p1_remaining_weight_headroom == 0.0

    # Total active weight is strictly capped at the modeled venue envelope (2,400)
    snap_full = gov_with_p3.venue_snapshot("hyperliquid", t + 2)
    assert snap_full["active_weight"] == 2400.0
    assert snap_full["active_weight"] <= snap_full["effective_weight_envelope"]

    d_p0_extra = gov_with_p3.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, t + 3)
    assert d_p0_extra.allowed is False
    assert "OVERDRAFT_CAP_EXCEEDED" in d_p0_extra.reason

    # Branch B: ZERO P3 load -> exact same P0 sequence produces identical admission outcomes!
    gov_no_p3 = PriorityRateLimitGovernor()
    d_clean_1920 = gov_no_p3.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1920, t + 1)
    assert d_clean_1920.allowed is True
    assert d_clean_1920.p0_remaining_weight_headroom == 0.0

    d_clean_extra = gov_no_p3.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, t + 3)
    assert d_clean_extra.allowed is False
    assert d_clean_extra.allowed == d_p0_extra.allowed
    assert d_clean_extra.reason == d_p0_extra.reason

    # Action-lane invariance: saturating P2 action slice (240 actions) leaves P0's 960 action budget intact
    gov_act = PriorityRateLimitGovernor()
    assert gov_act.request_permit("hyperliquid", PriorityTier.P2_OPEN_REBALANCE, 10, t, action_units=240).allowed is True
    snap_act = gov_act.venue_snapshot("hyperliquid", t + 1)
    assert snap_act["p0_remaining_action_headroom"] == 960.0
    assert snap_act["p1_remaining_action_headroom"] == 150.0
    assert gov_act.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 10, t + 2, action_units=960).allowed is True
    assert gov_act.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, t + 3, action_units=1).allowed is False


def test_regression_finding1_debt_state_p1_remains_alive_is_strictly_truthful() -> None:
    """Finding #1 (HIGH): Debt-state `p1_remains_alive` vs 2-weight P1 probe.

    `p1_remains_alive` and `p0_remains_alive` MUST be computed from whether actual P1/P0
    requests can currently be admitted (including overdraft debt state and both lanes).
    """
    t = 1_700_000_100_000
    gov = PriorityRateLimitGovernor()

    # 1. Enter P0 overdraft debt state (1,200 + 100 = 1,300 > 1,200 capacity)
    assert gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1200, t).allowed is True
    od = gov.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 100, t + 1)
    assert od.allowed is True
    assert od.overdraft_used is True

    # Record 429 in debt state: p1_remains_alive MUST be False while p0_remains_alive stays True
    bo_debt = gov.record_429("hyperliquid", t + 2)
    assert bo_debt.p0_remains_alive is True
    assert bo_debt.p1_remains_alive is False
    assert bo_debt.p0_remaining_weight_headroom == 620.0
    assert bo_debt.p1_remaining_weight_headroom == 0.0

    # Truthfulness check: an actual 2-weight P1 request MUST also be denied!
    p1_probe = gov.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 2, t + 3)
    assert p1_probe.allowed is False
    assert "OVERDRAFT_DEBT" in p1_probe.reason
    assert bo_debt.p1_remains_alive == p1_probe.allowed

    snap_debt = gov.venue_snapshot("hyperliquid", t + 4)
    assert snap_debt["p0_remains_alive"] is True
    assert snap_debt["p1_remains_alive"] is False
    assert snap_debt["p1_remaining_weight_headroom"] == 0.0

    # 2. Boundary check: only 1 weight of P1 headroom left (1,199/1,200) -> 2-weight P1 recon denied
    gov_edge = PriorityRateLimitGovernor()
    assert gov_edge.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1199, t).allowed is True
    bo_edge = gov_edge.record_429("hyperliquid", t + 1)
    assert bo_edge.p1_remaining_weight_headroom == 1.0
    assert bo_edge.p1_remains_alive is False
    assert gov_edge.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 2, t + 2).allowed is False

    # 3. Exhaust P0 emergency budget completely -> BOTH p0_remains_alive and p1_remains_alive are False
    gov_exhaust = PriorityRateLimitGovernor()
    assert gov_exhaust.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1920, t).allowed is True
    bo_ex = gov_exhaust.record_429("hyperliquid", t + 1)
    assert bo_ex.p0_remains_alive is False
    assert bo_ex.p1_remains_alive is False
    assert bo_ex.p0_remaining_weight_headroom == 0.0
    assert gov_exhaust.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 1, t + 2).allowed is False

    # 4. Healthy non-debt 429 state (even after full 480 P3 flood + 420 P0 floor):
    #    p1_remains_alive is True AND actual 2-weight P1 request succeeds!
    gov_ok = PriorityRateLimitGovernor()
    assert gov_ok.request_permit("hyperliquid", PriorityTier.P3_RESEARCH_POLL, 480, t).allowed is True
    assert gov_ok.request_permit("hyperliquid", PriorityTier.P0_KILL_REDUCE, 420, t + 1).allowed is True
    bo_ok = gov_ok.record_429("hyperliquid", t + 2)
    assert bo_ok.p0_remains_alive is True
    assert bo_ok.p1_remains_alive is True
    assert bo_ok.p1_remaining_weight_headroom == 300.0
    assert gov_ok.request_permit("hyperliquid", PriorityTier.P1_CANCEL_RECON, 2, t + 3).allowed is True


def test_regression_b2_1_p2_never_consumes_p1_headroom_or_liveness() -> None:
    """Audit B2 #1: P2 traffic MUST NEVER consume P1's dedicated headroom or flip p1_remains_alive.

    Repro: capacity=100 (P0 floor=35, P1 floor=25, lower slice=40, envelope=200), P0=60, P1=10:
      - With 0 P2 usage: 2-unit P1 succeeds and p1_remains_alive is True.
      - Admitting 40 units of P2 first (in either P2->P1->P0 or P2->P0->P1 order):
        2-unit P1 MUST STILL succeed, p1_remains_alive MUST remain True (using the exact same
        admission formula), total active weight stays <= effective_envelope (200), and P0's
        dedicated emergency budget (135 = 35 + 100) stays fully intact!
    """
    prof = VenueRateProfile(
        venue="audit100",
        label="Audit 100",
        window_ms=60_000,
        capacity_weight=Decimal("100"),
        address_action_budget=Decimal("100"),
        p0_reserve_frac=Decimal("0.35"),
        p1_reserve_frac=Decimal("0.25"),
        p0_emergency_overdraft_frac=Decimal("1.00"),
    )
    t = 1_700_000_200_000

    # Baseline: 0 P2 usage, P0=60, P1=10 -> 2-unit P1 succeeds, p1_remains_alive is True
    gov_clean = PriorityRateLimitGovernor(profiles={"audit100": prof})
    assert gov_clean.request_permit("audit100", PriorityTier.P0_KILL_REDUCE, 60, t).allowed is True
    assert gov_clean.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 10, t + 1).allowed is True
    # Attempting to admit P2 after P0=60, P1=10 is rejected (0 lower-tier headroom)
    assert gov_clean.request_permit("audit100", PriorityTier.P2_OPEN_REBALANCE, 1, t + 2).allowed is False
    snap_clean = gov_clean.venue_snapshot("audit100", t + 3)
    assert snap_clean["p1_remains_alive"] is True
    assert gov_clean.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 2, t + 4).allowed is True

    # Order A: Admit full P2=40 FIRST, then P1=10, then P0=60 -> 2-unit P1 STILL succeeds!
    gov_order_a = PriorityRateLimitGovernor(profiles={"audit100": prof})
    assert gov_order_a.request_permit("audit100", PriorityTier.P2_OPEN_REBALANCE, 40, t).allowed is True
    assert gov_order_a.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 10, t + 1).allowed is True
    assert gov_order_a.request_permit("audit100", PriorityTier.P0_KILL_REDUCE, 60, t + 2).allowed is True

    snap_a = gov_order_a.venue_snapshot("audit100", t + 3)
    assert snap_a["p1_remaining_weight_headroom"] == 15.0
    assert snap_a["p1_remains_alive"] is True
    assert snap_a["active_weight"] == 110.0
    assert snap_a["active_weight"] <= snap_a["effective_weight_envelope"]

    bo_a = gov_order_a.record_429("audit100", t + 4)
    assert bo_a.p1_remains_alive is True
    assert bo_a.p1_remaining_weight_headroom == 15.0

    d_p1_a = gov_order_a.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 2, t + 5)
    assert d_p1_a.allowed is True
    assert d_p1_a.status == PermitStatus.GRANTED
    assert d_p1_a.p1_remaining_weight_headroom == 13.0
    assert gov_order_a.venue_snapshot("audit100", t + 6)["p1_remains_alive"] is True

    # Order B: Admit P2=40 FIRST, then P0=60, then P1=10 -> 2-unit P1 STILL succeeds!
    gov_order_b = PriorityRateLimitGovernor(profiles={"audit100": prof})
    assert gov_order_b.request_permit("audit100", PriorityTier.P2_OPEN_REBALANCE, 40, t).allowed is True
    assert gov_order_b.request_permit("audit100", PriorityTier.P0_KILL_REDUCE, 60, t + 1).allowed is True
    assert gov_order_b.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 10, t + 2).allowed is True

    snap_b = gov_order_b.venue_snapshot("audit100", t + 3)
    assert snap_b["p1_remains_alive"] is True
    assert snap_b["p1_remaining_weight_headroom"] == 15.0

    d_p1_b = gov_order_b.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 2, t + 4)
    assert d_p1_b.allowed is True
    assert d_p1_b.status == PermitStatus.GRANTED

    # Exhausting P1's remaining 13 floor units (total P1=25) STILL leaves P0's full 135 budget
    # intact and enforces active_weight <= effective_weight_envelope (200) strictly!
    assert gov_order_b.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 13, t + 5).allowed is True
    assert gov_order_b.venue_snapshot("audit100", t + 6)["p1_remains_alive"] is False
    assert gov_order_b.request_permit("audit100", PriorityTier.P1_CANCEL_RECON, 1, t + 7).allowed is False
    assert gov_order_b.request_permit("audit100", PriorityTier.P0_KILL_REDUCE, 75, t + 8).allowed is True
    snap_end = gov_order_b.venue_snapshot("audit100", t + 9)
    assert snap_end["active_weight"] == 200.0
    assert snap_end["active_weight"] <= snap_end["effective_weight_envelope"]
    assert gov_order_b.request_permit("audit100", PriorityTier.P0_KILL_REDUCE, 1, t + 10).allowed is False
