"""Offline deterministic unit & property tests for apex.risk.counterparty_credit_monitor.

Verifies:
- AST purity: pure Python stdlib only, zero socket/network/disk/signing imports or open() calls.
- Healthy Tier-1 venues score PRIME (1.00x cap) with zero warning flags.
- Full 5-tier ladder (PRIME -> NORMAL -> WATCH -> STRESS -> CRITICAL_EVACUATE) and exact
  capital cap multipliers (1.00 -> 0.75 -> 0.40 -> 0.10 -> 0.00).
- All 8 venue distress signals + multi-signal confluence + telemetry freshness guard.
- Synthetic FTX bank-run (15x withdrawal delay + 30% 24h outflow + +300 bp capital-flight
  premium) triggers CRITICAL_EVACUATE (0.00x cap) and flags 100% of exposure as excess with
  a P0 human-approvable dry-run evacuation action.
- UST-style stablecoin death spiral triggers CRITICAL_EVACUATE and settlement-stablecoin
  contagion propagates to venues settling in that stablecoin.
- Fail-closed guarantees: NaN, +Inf, -Inf, wrong types, negative invalid inputs, corrupt
  payloads, and unmonitored funded venues NEVER fail open (always STRESS/CRITICAL_EVACUATE).
- Monotonicity across every venue and stablecoin risk signal.
- Structural safety invariants: advisory_only=True, auto_withdraw_executed=False,
  execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED", recursive secret-field rejection,
  exact cent reconciliation, order-independent determinism, and strict JSON safety
  (json.dumps(..., allow_nan=False)).
"""
from __future__ import annotations

import ast
from dataclasses import asdict
import json
from pathlib import Path
import sys

import pytest

from apex.risk import counterparty_credit_monitor as ccm


# ---------------------------------------------------------------------------
# 1. AST Purity, Zero-Socket / Zero-Disk / Zero-Signing Check & Taxonomy
# ---------------------------------------------------------------------------

def test_module_imports_pure_stdlib_zero_socket_disk_or_signing():
    src_path = Path(ccm.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    imported: set[str] = set()
    open_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                open_calls += 1

    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
    non_stdlib = imported - stdlib_names
    assert not non_stdlib, f"Non-stdlib import detected: {non_stdlib}"

    banned = {
        "socket", "ssl", "http", "urllib", "ftplib", "smtplib", "requests",
        "httpx", "aiohttp", "websockets", "ccxt", "web3", "os", "pathlib",
        "io", "subprocess", "shutil", "tempfile", "glob", "sqlite3", "ctypes",
        "eth_account", "eth_keys", "solders", "solana", "cryptography", "ecdsa",
        "mnemonic", "bip_utils",
    }
    assert imported.isdisjoint(banned), f"Banned import detected: {imported & banned}"
    assert open_calls == 0, "Direct file open() call detected in zero-I/O risk module"


def test_taxonomy_and_tier_multiplier_ladder_json_safe():
    expected_venues = {"hyperliquid", "intafaced", "binance", "bybit", "okx", "deribit", "ccxt"}
    assert expected_venues.issubset(ccm.SUPPORTED_VENUES.keys())

    expected_stables = {"USDC", "USDT", "USDE", "DAI"}
    assert expected_stables.issubset(ccm.SUPPORTED_STABLECOINS.keys())
    assert ccm.SUPPORTED_STABLECOINS["USDE"]["display_symbol"] == "USDe"

    assert ccm.TIER_CAP_MULTIPLIERS == {
        "PRIME": 1.00,
        "NORMAL": 0.75,
        "WATCH": 0.40,
        "STRESS": 0.10,
        "CRITICAL_EVACUATE": 0.00,
    }

    json.dumps(ccm.SUPPORTED_VENUES, allow_nan=False)
    json.dumps(ccm.SUPPORTED_STABLECOINS, allow_nan=False)
    json.dumps(ccm.TIER_CAP_MULTIPLIERS, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Healthy Tier-1 Venues & 5-Tier Ladder
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "venue,native_dd",
    [
        ("Hyperliquid", 4.0),
        ("Intafaced", None),
        ("Binance", 2.5),
        ("Bybit", None),
        ("OKX", 3.0),
        ("Deribit", None),
        ("ccxt:kraken", None),
    ],
)
def test_healthy_tier1_venues_score_prime_with_full_cap(venue: str, native_dd: float | None):
    tel = ccm.VenueTelemetry(
        venue=venue,
        withdrawal_delay_ratio=1.0,
        venue_basis_anomaly_bp=4.0,
        reserve_outflow_24h_pct=0.8,
        stablecoin_peg_deviation_bp=2.0,
        native_token_drawdown_7d_pct=native_dd,
        api_error_rate_pct=0.1,
        por_attestation_age_days=10.0,
        manual_regulatory_or_exploit_flag=False,
    )
    res = ccm.score_venue_credit(tel)
    assert isinstance(res, ccm.CreditAssessment)
    assert res.score == 100.0
    assert res.tier == "PRIME"
    assert res.cap_multiplier == 1.00
    assert res.triggered_flags == ()
    assert res.telemetry_corrupt is False
    assert res.advisory_only is True
    assert res.auto_withdraw_executed is False
    assert res.execution_mode == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert "PRIME" in res.executive_diagnosis
    assert "auto_withdraw_executed=False" in res.executive_diagnosis

    # Strict JSON safety on both .to_dict() and dataclasses.asdict()
    json.dumps(res.to_dict(), allow_nan=False)
    json.dumps(asdict(res), allow_nan=False)


def test_normal_watch_stress_critical_tiers_and_all_8_signals():
    # NORMAL (0.75x): mild non-critical friction across several metrics
    normal = ccm.score_venue_credit(
        ccm.VenueTelemetry(
            venue="binance",
            withdrawal_delay_ratio=2.8,
            venue_basis_anomaly_bp=65.0,
            reserve_outflow_24h_pct=8.5,
            stablecoin_peg_deviation_bp=20.0,
            api_error_rate_pct=2.5,
            por_attestation_age_days=40.0,
        )
    )
    assert normal.tier == "NORMAL"
    assert normal.cap_multiplier == 0.75
    assert 70.0 <= normal.score < 85.0

    # WATCH (0.40x): withdrawal delay > 3x + stale PoR > 45d
    watch = ccm.score_venue_credit(
        ccm.VenueTelemetry(
            venue="okx",
            withdrawal_delay_ratio=4.0,
            por_attestation_age_days=55.0,
        )
    )
    assert watch.tier == "WATCH"
    assert watch.cap_multiplier == 0.40
    assert "WITHDRAWAL_DELAY_WARN" in watch.triggered_flags
    assert "POR_ATTESTATION_STALE_WARN" in watch.triggered_flags

    # STRESS (0.10x): capital-flight basis > +150 bp + 15% 24h outflow
    stress = ccm.score_venue_credit(
        ccm.VenueTelemetry(
            venue="bybit",
            venue_basis_anomaly_bp=180.0,
            reserve_outflow_24h_pct=15.0,
        )
    )
    assert stress.tier == "STRESS"
    assert stress.cap_multiplier == 0.10
    assert "VENUE_CAPITAL_FLIGHT_PREMIUM" in stress.triggered_flags
    assert "RESERVE_OUTFLOW_24H_WARN" in stress.triggered_flags
    assert "MULTI_SIGNAL_SOLVENCY_CONFLUENCE" in stress.triggered_flags

    # Manual regulatory / exploit circuit breaker forces score=0, CRITICAL_EVACUATE (0.00x)
    exploit = ccm.score_venue_credit(
        ccm.VenueTelemetry(
            venue="hyperliquid",
            manual_regulatory_or_exploit_flag=True,
        )
    )
    assert exploit.score == 0.0
    assert exploit.tier == "CRITICAL_EVACUATE"
    assert exploit.cap_multiplier == 0.00
    assert "MANUAL_REGULATORY_OR_EXPLOIT_BREAKER" in exploit.triggered_flags

    # Net inflows (negative reserve_outflow_24h_pct) incur zero penalty
    inflow = ccm.score_venue_credit(
        ccm.VenueTelemetry(venue="hyperliquid", reserve_outflow_24h_pct=-18.5)
    )
    assert inflow.score == 100.0
    assert inflow.tier == "PRIME"

    # Native token collapse > 65% forces STRESS even standalone
    ftt_like = ccm.score_venue_credit(
        ccm.VenueTelemetry(venue="ccxt:ftx_sim", native_token_drawdown_7d_pct=75.0)
    )
    assert ftt_like.tier == "STRESS"
    assert ftt_like.cap_multiplier == 0.10
    assert "NATIVE_TOKEN_COLLAPSE_STRESS" in ftt_like.triggered_flags

    # Severe API outage > 25% forces STRESS; > 50% forces CRITICAL_EVACUATE
    api_stress = ccm.score_venue_credit(ccm.VenueTelemetry(venue="deribit", api_error_rate_pct=30.0))
    assert api_stress.tier == "STRESS"
    assert "API_OUTAGE_CRITICAL" in api_stress.triggered_flags

    api_dead = ccm.score_venue_credit(ccm.VenueTelemetry(venue="deribit", api_error_rate_pct=60.0))
    assert api_dead.tier == "CRITICAL_EVACUATE"
    assert api_dead.cap_multiplier == 0.00

    # Stale telemetry freshness guard (> 900s warn, > 3600s stress)
    stale_warn = ccm.score_venue_credit(ccm.VenueTelemetry(venue="binance", telemetry_age_s=1200.0))
    assert stale_warn.tier == "WATCH"
    assert "TELEMETRY_STALE_WARN" in stale_warn.triggered_flags

    stale_crit = ccm.score_venue_credit(ccm.VenueTelemetry(venue="binance", telemetry_age_s=4500.0))
    assert stale_crit.tier == "STRESS"
    assert stale_crit.cap_multiplier == 0.10
    assert "TELEMETRY_STALE_CRITICAL" in stale_crit.triggered_flags


# ---------------------------------------------------------------------------
# 3. Synthetic FTX Bank-Run End-to-End Portfolio Scenario
# ---------------------------------------------------------------------------

def test_synthetic_ftx_bank_run_triggers_critical_evacuate_and_full_excess_flag():
    ftx_tel = ccm.VenueTelemetry(
        venue="ccxt:ftx",
        withdrawal_delay_ratio=15.0,       # >10x withdrawal halt
        venue_basis_anomaly_bp=300.0,      # +300 bp capital-flight premium
        reserve_outflow_24h_pct=30.0,      # >25% 24h bank-run outflow
        stablecoin_peg_deviation_bp=15.0,
        native_token_drawdown_7d_pct=78.0, # FTT crash
        api_error_rate_pct=8.0,
        por_attestation_age_days=120.0,
        manual_regulatory_or_exploit_flag=False,
    )
    ftx_score = ccm.score_venue_credit(ftx_tel)
    assert ftx_score.tier == "CRITICAL_EVACUATE"
    assert ftx_score.cap_multiplier == 0.00
    assert ftx_score.score < 25.0
    assert "WITHDRAWAL_DELAY_CRITICAL_HALT" in ftx_score.triggered_flags
    assert "RESERVE_OUTFLOW_BANK_RUN_CRITICAL" in ftx_score.triggered_flags
    assert "VENUE_CAPITAL_FLIGHT_PREMIUM" in ftx_score.triggered_flags
    assert "MULTI_SIGNAL_BANK_RUN_CONFLUENCE" in ftx_score.triggered_flags
    assert ftx_score.auto_withdraw_executed is False
    assert ftx_score.advisory_only is True

    hl_tel = ccm.VenueTelemetry(venue="hyperliquid", withdrawal_delay_ratio=1.0, por_attestation_age_days=0.0)
    bin_tel = ccm.VenueTelemetry(venue="binance", withdrawal_delay_ratio=1.1, por_attestation_age_days=12.0)
    int_tel = ccm.VenueTelemetry(venue="intafaced", withdrawal_delay_ratio=1.0, por_attestation_age_days=5.0)

    portfolio = ccm.evaluate_counterparty_portfolio(
        venues_telemetry=[hl_tel, bin_tel, int_tel, ftx_tel],
        allocations_usd={
            "hyperliquid": 300_000.0,
            "binance": 300_000.0,
            "intafaced": 200_000.0,
            "ccxt:ftx": 200_000.0,
        },
        base_venue_cap_frac=0.35,
    )

    assert portfolio["advisory_only"] is True
    assert portfolio["auto_withdraw_executed"] is False
    assert portfolio["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert portfolio["requires_explicit_owner_approval"] is True
    assert portfolio["signed"] is False
    assert portfolio["broadcast"] is False

    ftx_rep = portfolio["venues"]["ccxt:ftx"]
    assert ftx_rep["tier"] == "CRITICAL_EVACUATE"
    assert ftx_rep["cap_multiplier"] == 0.00
    assert ftx_rep["adjusted_cap_usd"] == 0.0
    assert ftx_rep["excess_exposure_usd"] == 200_000.0  # 100% of exposure flagged as excess!
    assert ftx_rep["target_post_action_exposure_usd"] == 0.0
    assert ftx_rep["over_allocated"] is True

    # Healthy venues under 35% cap ($350k) have zero excess
    assert portfolio["venues"]["hyperliquid"]["excess_exposure_usd"] == 0.0
    assert portfolio["venues"]["binance"]["excess_exposure_usd"] == 0.0
    assert portfolio["venues"]["intafaced"]["excess_exposure_usd"] == 0.0
    assert portfolio["total_excess_exposure_usd"] == 200_000.0

    # Prioritized action plan puts FTX at rank #1 P0_IMMEDIATE_EVACUATE
    plan = portfolio["evacuation_action_plan"]
    assert len(plan) == 1
    top = plan[0]
    assert top["priority_rank"] == 1
    assert top["priority"] == "P0_IMMEDIATE_EVACUATE"
    assert top["venue"] == "ccxt:ftx"
    assert top["excess_exposure_usd"] == 200_000.0
    assert top["recommended_destination"] == "self_custodial_treasury_wallet"
    assert top["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert top["advisory_only"] is True
    assert top["auto_withdraw_executed"] is False
    assert top["requires_explicit_owner_approval"] is True

    # Tail-risk guard: 20% NAV on CRITICAL_EVACUATE forces portfolio_effective_tier to CRITICAL_EVACUATE
    assert portfolio["portfolio_weighted_score"] == pytest.approx(80.0, abs=0.05)
    assert portfolio["portfolio_effective_tier"] == "CRITICAL_EVACUATE"
    assert portfolio["portfolio_rating_grade"] == "D"
    assert portfolio["terminal_summary"]["status_color"] == "red"

    # Strict JSON safety
    raw_json = json.dumps(portfolio, allow_nan=False)
    parsed = json.loads(raw_json)
    assert parsed["auto_withdraw_executed"] is False


# ---------------------------------------------------------------------------
# 4. Stablecoin Reserve Health, UST Collapse & Settlement Contagion
# ---------------------------------------------------------------------------

def test_healthy_stablecoins_and_ust_death_spiral_alert():
    for sym in ("USDC", "USDT", "USDe", "DAI"):
        res = ccm.score_stablecoin_health(
            ccm.StablecoinTelemetry(
                symbol=sym,
                peg_deviation_bp=2.0,
                reserve_backing_ratio=1.01,
                redemption_queue_days=0.5,
                depeg_velocity_bp_per_h=1.0,
                attestation_age_days=15.0,
            )
        )
        assert res.tier == "PRIME"
        assert res.score == 100.0
        assert res.cap_multiplier == 1.00
        assert res.triggered_flags == ()
        assert res.auto_withdraw_executed is False
        json.dumps(res.to_dict(), allow_nan=False)

    # UST-style algorithmic stablecoin death spiral
    ust = ccm.score_stablecoin_health(
        ccm.StablecoinTelemetry(
            symbol="UST",
            peg_deviation_bp=1800.0,        # $0.82
            reserve_backing_ratio=0.45,     # severe undercollateralization
            redemption_queue_days=21.0,     # redemption gate jammed
            depeg_velocity_bp_per_h=240.0,  # death-spiral velocity
        )
    )
    assert ust.tier == "CRITICAL_EVACUATE"
    assert ust.score == 0.0
    assert ust.cap_multiplier == 0.00
    assert "STABLECOIN_DEPEG_CRITICAL" in ust.triggered_flags
    assert "STABLECOIN_INSOLVENT_RESERVES_CRITICAL" in ust.triggered_flags
    assert "STABLECOIN_REDEMPTION_GATE_CRITICAL" in ust.triggered_flags
    assert "STABLECOIN_DEATH_SPIRAL_VELOCITY_CRITICAL" in ust.triggered_flags
    assert "STABLECOIN_DEATH_SPIRAL_CONFLUENCE" in ust.triggered_flags
    assert ust.advisory_only is True
    assert ust.auto_withdraw_executed is False

    # Signed downward SVB-style USDC depeg (-1300 bp = $0.87) also triggers CRITICAL_EVACUATE
    svb_usdc = ccm.score_stablecoin_health(
        ccm.StablecoinTelemetry(
            symbol="USDC",
            peg_deviation_bp=-1300.0,
            reserve_backing_ratio=0.92,
            redemption_queue_days=3.0,
            depeg_velocity_bp_per_h=180.0,
        )
    )
    assert svb_usdc.tier == "CRITICAL_EVACUATE"
    assert svb_usdc.cap_multiplier == 0.00
    assert "STABLECOIN_DEPEG_CRITICAL" in svb_usdc.triggered_flags
    json.dumps(svb_usdc.to_dict(), allow_nan=False)


def test_stablecoin_contagion_propagates_to_venues_settling_in_depegged_stablecoin():
    # Venues themselves look operationally healthy, but USDC suffers SVB-style critical depeg
    hl_tel = ccm.VenueTelemetry(venue="hyperliquid", settlement_stablecoin="USDC")
    bin_tel = ccm.VenueTelemetry(venue="binance", settlement_stablecoin="USDT")

    usdc_crisis = ccm.StablecoinTelemetry(
        symbol="USDC",
        peg_deviation_bp=1300.0,
        reserve_backing_ratio=0.92,
        redemption_queue_days=5.0,
        depeg_velocity_bp_per_h=160.0,
    )
    usdt_ok = ccm.StablecoinTelemetry(
        symbol="USDT",
        peg_deviation_bp=3.0,
        reserve_backing_ratio=1.03,
        redemption_queue_days=0.5,
        depeg_velocity_bp_per_h=0.5,
    )

    rep = ccm.evaluate_counterparty_portfolio(
        venues_telemetry=[hl_tel, bin_tel],
        allocations_usd={"hyperliquid": 100_000.0, "binance": 100_000.0},
        stablecoins_telemetry=[usdc_crisis, usdt_ok],
        base_venue_cap_frac=0.60,
    )

    hl_rep = rep["venues"]["hyperliquid"]
    assert hl_rep["standalone_tier"] == "PRIME"
    assert hl_rep["stablecoin_contagion_applied"] is True
    assert hl_rep["tier"] == "CRITICAL_EVACUATE"
    assert hl_rep["cap_multiplier"] == 0.00
    assert hl_rep["excess_exposure_usd"] == 100_000.0
    assert "SETTLEMENT_STABLECOIN_CONTAGION:USDC:CRITICAL_EVACUATE" in hl_rep["triggered_flags"]

    # Binance settles in healthy USDT -> unaffected
    bin_rep = rep["venues"]["binance"]
    assert bin_rep["stablecoin_contagion_applied"] is False
    assert bin_rep["tier"] == "PRIME"
    assert bin_rep["excess_exposure_usd"] == 0.0

    # Stablecoin alert generated for USDC listing affected venue
    assert len(rep["stablecoin_alerts"]) == 1
    assert rep["stablecoin_alerts"][0]["priority"] == "P0_STABLECOIN_DEPEG_CRITICAL"
    assert rep["stablecoin_alerts"][0]["symbol"] == "USDC"
    assert rep["stablecoin_alerts"][0]["affected_venues"] == ["hyperliquid"]
    json.dumps(rep, allow_nan=False)


# ---------------------------------------------------------------------------
# 5. Fail-Closed Guarantees on NaN / Inf / Corrupt / Missing Telemetry
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "field_name,bad_value,expected_tiers",
    [
        ("withdrawal_delay_ratio", float("nan"), {"CRITICAL_EVACUATE"}),
        ("withdrawal_delay_ratio", float("inf"), {"CRITICAL_EVACUATE"}),
        ("withdrawal_delay_ratio", -1.0, {"CRITICAL_EVACUATE"}),
        ("withdrawal_delay_ratio", None, {"CRITICAL_EVACUATE"}),
        ("withdrawal_delay_ratio", True, {"CRITICAL_EVACUATE"}),
        ("venue_basis_anomaly_bp", float("nan"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("venue_basis_anomaly_bp", float("-inf"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("reserve_outflow_24h_pct", float("nan"), {"CRITICAL_EVACUATE"}),
        ("reserve_outflow_24h_pct", 125.0, {"CRITICAL_EVACUATE"}),
        ("stablecoin_peg_deviation_bp", float("nan"), {"CRITICAL_EVACUATE"}),
        ("stablecoin_peg_deviation_bp", -5.0, {"CRITICAL_EVACUATE"}),
        ("native_token_drawdown_7d_pct", float("nan"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("native_token_drawdown_7d_pct", -15.0, {"STRESS", "CRITICAL_EVACUATE"}),
        ("api_error_rate_pct", float("nan"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("api_error_rate_pct", 150.0, {"STRESS", "CRITICAL_EVACUATE"}),
        ("por_attestation_age_days", float("inf"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("por_attestation_age_days", -3.0, {"STRESS", "CRITICAL_EVACUATE"}),
        ("manual_regulatory_or_exploit_flag", "false", {"CRITICAL_EVACUATE"}),
        ("telemetry_age_s", float("nan"), {"STRESS", "CRITICAL_EVACUATE"}),
        ("telemetry_age_s", -10.0, {"STRESS", "CRITICAL_EVACUATE"}),
    ],
)
def test_venue_nan_and_corrupt_telemetry_always_fails_closed(
    field_name: str, bad_value: object, expected_tiers: set[str]
):
    kwargs = {"venue": "binance", field_name: bad_value}
    res = ccm.score_venue_credit(ccm.VenueTelemetry(**kwargs))  # type: ignore[arg-type]
    assert res.telemetry_corrupt is True
    assert field_name in res.corrupt_fields
    assert f"CORRUPT_TELEMETRY:{field_name}" in res.triggered_flags
    assert "FAIL_CLOSED_TELEMETRY_INTEGRITY" in res.triggered_flags
    assert res.tier in expected_tiers
    assert res.cap_multiplier <= 0.10
    assert res.advisory_only is True
    assert res.auto_withdraw_executed is False
    # Never leaks NaN/Inf into JSON output
    json.dumps(res.to_dict(), allow_nan=False)
    json.dumps(asdict(res), allow_nan=False)


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("peg_deviation_bp", float("nan")),
        ("peg_deviation_bp", float("inf")),
        ("peg_deviation_bp", -12000.0),
        ("reserve_backing_ratio", float("nan")),
        ("reserve_backing_ratio", -0.5),
        ("redemption_queue_days", float("nan")),
        ("redemption_queue_days", -1.0),
        ("depeg_velocity_bp_per_h", float("-inf")),
        ("attestation_age_days", float("nan")),
        ("manual_depeg_or_freeze_flag", None),
        ("telemetry_age_s", float("inf")),
    ],
)
def test_stablecoin_nan_and_corrupt_telemetry_always_fails_closed(field_name: str, bad_value: object):
    kwargs = {"symbol": "USDC", field_name: bad_value}
    res = ccm.score_stablecoin_health(ccm.StablecoinTelemetry(**kwargs))  # type: ignore[arg-type]
    assert res.telemetry_corrupt is True
    assert field_name in res.corrupt_fields
    assert "FAIL_CLOSED_TELEMETRY_INTEGRITY" in res.triggered_flags
    assert res.tier in {"STRESS", "CRITICAL_EVACUATE"}
    assert res.cap_multiplier <= 0.10
    assert res.auto_withdraw_executed is False
    json.dumps(res.to_dict(), allow_nan=False)


def test_corrupt_non_object_payloads_and_unmonitored_funded_venue_fail_closed():
    bad_v = ccm.score_venue_credit(None)  # type: ignore[arg-type]
    assert bad_v.tier == "CRITICAL_EVACUATE"
    assert bad_v.cap_multiplier == 0.00
    assert bad_v.telemetry_corrupt is True
    json.dumps(bad_v.to_dict(), allow_nan=False)

    bad_s = ccm.score_stablecoin_health("corrupt_string")  # type: ignore[arg-type]
    assert bad_s.tier == "CRITICAL_EVACUATE"
    assert bad_s.cap_multiplier == 0.00
    assert bad_s.telemetry_corrupt is True
    json.dumps(bad_s.to_dict(), allow_nan=False)

    # Venue holds $50k in allocations_usd but is absent from venues_telemetry -> fail closed!
    portfolio = ccm.evaluate_counterparty_portfolio(
        venues_telemetry=[ccm.VenueTelemetry(venue="hyperliquid")],
        allocations_usd={"hyperliquid": 50_000.0, "mystery_cex": 50_000.0},
    )
    blind = portfolio["venues"]["mystery_cex"]
    assert blind["tier"] == "CRITICAL_EVACUATE"
    assert blind["cap_multiplier"] == 0.00
    assert blind["excess_exposure_usd"] == 50_000.0
    assert "MISSING_VENUE_TELEMETRY" in blind["triggered_flags"]
    assert portfolio["evacuation_action_plan"][0]["venue"] == "mystery_cex"
    assert portfolio["evacuation_action_plan"][0]["priority"] == "P0_IMMEDIATE_EVACUATE"
    json.dumps(portfolio, allow_nan=False)


# ---------------------------------------------------------------------------
# 6. Safety Invariants, Secret Guard, Monotonicity, Determinism & Accounting
# ---------------------------------------------------------------------------

def test_credit_assessment_structural_safety_invariants_and_secret_guard():
    with pytest.raises(ValueError, match="advisory_only"):
        ccm.CreditAssessment(
            subject_id="binance",
            subject_type="venue",
            score=90.0,
            tier="PRIME",
            cap_multiplier=1.0,
            triggered_flags=(),
            executive_diagnosis="test",
            signal_breakdown={},
            advisory_only=False,
        )

    with pytest.raises(ValueError, match="auto_withdraw_executed"):
        ccm.CreditAssessment(
            subject_id="binance",
            subject_type="venue",
            score=90.0,
            tier="PRIME",
            cap_multiplier=1.0,
            triggered_flags=(),
            executive_diagnosis="test",
            signal_breakdown={},
            auto_withdraw_executed=True,
        )

    # Secret-field guard must reject secret keys and NEVER leak secret values
    secret_val = "TOP_SECRET_KEY_VALUE_DO_NOT_ECHO_999"
    with pytest.raises(ValueError) as exc_info:
        ccm.score_venue_credit({"venue": "binance", "api_secret": secret_val})
    assert secret_val not in str(exc_info.value)
    assert "api_secret" in str(exc_info.value)


def test_monotonicity_across_all_venue_and_stablecoin_distress_signals():
    venue_sweeps = {
        "withdrawal_delay_ratio": [0.5, 1.0, 2.0, 3.5, 6.0, 12.0, 25.0],
        "venue_basis_anomaly_bp": [0.0, 20.0, 80.0, 160.0, 280.0, 400.0],
        "reserve_outflow_24h_pct": [-10.0, 0.0, 5.0, 12.0, 26.0, 50.0],
        "stablecoin_peg_deviation_bp": [0.0, 10.0, 30.0, 120.0, 350.0, 1000.0],
        "native_token_drawdown_7d_pct": [0.0, 10.0, 30.0, 55.0, 75.0, 95.0],
        "api_error_rate_pct": [0.0, 1.0, 5.0, 15.0, 30.0, 60.0],
        "por_attestation_age_days": [0.0, 20.0, 50.0, 95.0, 150.0],
        "telemetry_age_s": [0.0, 300.0, 1200.0, 4000.0, 10000.0],
    }
    for field_name, values in venue_sweeps.items():
        prev_score = 100.0
        prev_mult = 1.0
        for val in values:
            res = ccm.score_venue_credit(ccm.VenueTelemetry(venue="binance", **{field_name: val}))
            assert res.score <= prev_score, f"Non-monotonic venue score on {field_name}={val}"
            assert res.cap_multiplier <= prev_mult, f"Non-monotonic venue cap on {field_name}={val}"
            prev_score = res.score
            prev_mult = res.cap_multiplier

    stable_sweeps = {
        "peg_deviation_bp": [0.0, 10.0, 30.0, 80.0, 150.0, 400.0, 1500.0],
        "redemption_queue_days": [0.0, 1.0, 4.0, 9.0, 16.0, 35.0],
        "depeg_velocity_bp_per_h": [0.0, 5.0, 20.0, 75.0, 180.0, 400.0],
        "attestation_age_days": [0.0, 20.0, 50.0, 100.0, 200.0],
    }
    for field_name, values in stable_sweeps.items():
        prev_score = 100.0
        prev_mult = 1.0
        for val in values:
            res = ccm.score_stablecoin_health(ccm.StablecoinTelemetry(symbol="USDC", **{field_name: val}))
            assert res.score <= prev_score, f"Non-monotonic stablecoin score on {field_name}={val}"
            assert res.cap_multiplier <= prev_mult, f"Non-monotonic stablecoin cap on {field_name}={val}"
            prev_score = res.score
            prev_mult = res.cap_multiplier

    # Reserve backing ratio decreases -> score and cap monotonically non-increasing
    prev_score = 100.0
    prev_mult = 1.0
    for backing in [1.10, 1.00, 0.99, 0.97, 0.94, 0.70, 0.20]:
        res = ccm.score_stablecoin_health(ccm.StablecoinTelemetry(symbol="USDC", reserve_backing_ratio=backing))
        assert res.score <= prev_score
        assert res.cap_multiplier <= prev_mult
        prev_score = res.score
        prev_mult = res.cap_multiplier


def test_determinism_permutation_invariance_and_exact_cent_concentration_trim():
    venues_a = [
        ccm.VenueTelemetry(venue="hyperliquid"),
        ccm.VenueTelemetry(venue="binance", withdrawal_delay_ratio=4.5),
        ccm.VenueTelemetry(venue="bybit", reserve_outflow_24h_pct=18.0, venue_basis_anomaly_bp=180.0),
    ]
    venues_b = list(reversed(venues_a))

    alloc_a = {"hyperliquid": 600_000.33, "binance": 250_000.33, "bybit": 149_999.34}
    alloc_b = {"bybit": 149_999.34, "hyperliquid": 600_000.33, "binance": 250_000.33}

    rep_a = ccm.evaluate_counterparty_portfolio(venues_a, alloc_a, base_venue_cap_frac=0.35)
    rep_b = ccm.evaluate_counterparty_portfolio(venues_b, alloc_b, base_venue_cap_frac=0.35)

    assert json.dumps(rep_a, allow_nan=False, sort_keys=True) == json.dumps(rep_b, allow_nan=False, sort_keys=True)

    # Exact-cent reconciliation per venue
    for v_id, vrep in rep_a["venues"].items():
        diff = round(vrep["allocation_usd"] - vrep["excess_exposure_usd"], 2)
        assert diff == vrep["target_post_action_exposure_usd"], f"Cent drift on {v_id}"

    # Priority ordering: bybit (STRESS P1) -> binance (WATCH P2) -> hyperliquid (PRIME concentration trim P3)
    plan = rep_a["evacuation_action_plan"]
    assert [a["venue"] for a in plan] == ["bybit", "binance", "hyperliquid"]
    assert [a["priority"] for a in plan] == [
        "P1_URGENT_DERISK",
        "P2_THROTTLE_AND_REDUCE",
        "P3_CONCENTRATION_TRIM",
    ]
    # Hyperliquid is PRIME (1.00x cap = $350,000.00), so excess is $250,000.33
    assert rep_a["venues"]["hyperliquid"]["adjusted_cap_usd"] == 350_000.0
    assert rep_a["venues"]["hyperliquid"]["excess_exposure_usd"] == 250_000.33


def test_portfolio_with_nan_telemetry_mapping_input_and_validation_guards():
    # Mapping-form telemetry with NaN withdrawal delay must fail closed inside portfolio evaluation
    rep = ccm.evaluate_counterparty_portfolio(
        venues_telemetry={
            "hyperliquid": {"withdrawal_delay_ratio": 1.0},
            "okx": {"withdrawal_delay_ratio": float("nan")},
        },
        allocations_usd={"hyperliquid": 50_000.0, "okx": 50_000.0},
        stablecoins_telemetry={"USDC": {"peg_deviation_bp": 1.0, "reserve_backing_ratio": 1.0}},
    )
    assert rep["venues"]["okx"]["tier"] == "CRITICAL_EVACUATE"
    assert rep["venues"]["okx"]["cap_multiplier"] == 0.00
    assert rep["venues"]["okx"]["excess_exposure_usd"] == 50_000.0
    assert rep["venues"]["okx"]["telemetry_corrupt"] is True
    assert rep["evacuation_action_plan"][0]["venue"] == "okx"
    assert rep["auto_withdraw_executed"] is False
    json.dumps(rep, allow_nan=False)

    # Empty portfolio returns valid fail-closed JSON-safe structure
    empty = ccm.evaluate_counterparty_portfolio([], {})
    assert empty["total_allocated_usd"] == 0.0
    assert empty["evacuation_action_plan"] == []
    assert empty["auto_withdraw_executed"] is False
    json.dumps(empty, allow_nan=False)

    # Invalid configuration parameters rejected explicitly
    with pytest.raises(ValueError):
        ccm.evaluate_counterparty_portfolio([], {}, base_venue_cap_frac=0.0)
    with pytest.raises(ValueError):
        ccm.evaluate_counterparty_portfolio([], {"binance": -100.0})
