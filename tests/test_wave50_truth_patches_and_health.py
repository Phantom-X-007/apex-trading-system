"""Wave 50-6 verification suite: Truth Patches & Header/Venue Connectivity Health Audit (Pure Lane A).

Covers:
  1. ``SAFE_PROSE_SECRET_STRIP_RE``, ``SAFE_LIVE_TRACK_SECRET_RE``, and ``redact_prose_safely``:
     - Fixes P12 ``"ri[redacted]"`` bug (preserves ``risk-reducing``, ``task-based``,
       ``desk-level``, ``mask-only``, ``flask-app``, etc. verbatim).
     - Redacts real ``sk-``, ``pk_``, ``rk-``, ``ghp_``, ``github_pat_``, ``xoxb-``,
       ``AKIA``, ``AIza``, 64-hex private keys (0x and bare), PEM blocks, Bearer tokens,
       and inline credential assignments; masks 40-hex EVM addresses.
  2. ``coerce_flashloan_mev_suite_shape``:
     - Normalizes BOTH flat ``grand_main_summary.json`` payloads (including the live
       builder output of ``apex_grand_combined_main_stack._build_flashloan_mev_suite``)
       AND nested ``safety_verifier``/``allocator_summary`` payloads.
     - Computes exact ``Decimal`` allocator totals when missing and drops cleanly into
       ``apex2_data._normalize_flashloan_mev_suite``.
     - Strictly fails closed on any ``BLOCK`` gate, malformed gate, duplicate gate number,
       incomplete gate set, live-order flags, live-data provenance flags, or NaN/Inf.
  3. ``read_active_testnet_runner``:
     - Reads valid ``[a-z0-9_]{2,32}`` runner names (e.g., ``stack_core``) safely from
       either ``<state_root>/testnet/runner.txt`` or ``<repo_root>/state/testnet/runner.txt``.
     - Falls back cleanly on missing files and rejects traversal, injection, uppercase,
       oversized files, invalid UTF-8, and symlinks.
  4. ``classify_setup_and_header_health``:
     - Diagnoses ``1 STALE``, ``Loops 7/8``, ``16 SIM FIXTURES``, and ``Setup 6/12`` across
       healthy live, healthy pre-account, stale-feeds-only, engineering-failure, and empty states.
  5. Additive pure-stdlib upgrades in ``venue_connectivity.py`` and ``cockpit_data.py``.
  6. AST stdlib purity and live-reachability safety when imported by ``apex/app/data.py``.
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Dict, List

import pytest

from apex.app import apex2_data as A2
from apex.app import cockpit_data as CD
from apex.app import venue_connectivity as VC
from apex.app import w50_truth_patches as TP
from apex.fund import apex_grand_combined_main_stack as GM
from tests import test_live_reachability as LR

ROOT = Path(__file__).resolve().parents[1]
W50_PY = ROOT / "apex" / "app" / "w50_truth_patches.py"


# --------------------------------------------------------------------------- helpers
def _make_8_gates(override_index: int | None = None, override_fields: Dict[str, Any] | None = None) -> List[Dict[str, Any]]:
    names = [
        "sandwich_and_slippage_tightness",
        "execution_channel_and_mempool_protection",
        "token_and_callback_reentrancy_surface",
        "atomic_profit_conservation",
        "gas_and_blob_fee_surge_stress",
        "oracle_freshness_and_twap_manipulation",
        "leverage_loop_liquidation_cascade_stress",
        "capital_at_risk_and_revert_circuit_breaker",
    ]
    gates = [
        {
            "gate_number": i + 1,
            "gate_name": name,
            "status": "PASS",
            "summary": f"PASS: gate {i + 1} verified in dry-run preflight.",
        }
        for i, name in enumerate(names)
    ]
    if override_index is not None and override_fields is not None:
        gates[override_index] = {**gates[override_index], **override_fields}
    return gates


def _flat_grand_main_flashloan_payload() -> Dict[str, Any]:
    return {
        "provenance_tier": "DRY_RUN_PLAN_ONLY_FLASHLOAN_MEV",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "advisory_only": True,
        "is_live_data": False,
        "live_claims": False,
        "real_historical_market_data": False,
        "vectors_count": 6,
        "vectors": [
            {
                "vector_id": "V1_ATOMIC_DEX_ARB",
                "display_name": "V1: 0-bp Multi-DEX Atomic Arbitrage",
                "chain": "ethereum",
                "provider": "uniswap_v4",
                "provider_fee_bp": 0.0,
                "channel": "private_bundle",
                "executable": True,
                "flashloan_notional_usd": 14392.50,
                "required_margin_usd": 250.00,
                "gas_cost_usd": 2.40,
                "expected_net_profit_usd": 33.76,
                "daily_expected_net_profit_usd": 33.76,
            },
            {
                "vector_id": "V2_OEV_LIQUIDATION",
                "display_name": "V2: Zero-Capital DeFi Liquidation & OEV Keeper",
                "chain": "arbitrum",
                "provider": "morpho_blue",
                "provider_fee_bp": 0.0,
                "channel": "oev_auction",
                "executable": True,
                "flashloan_notional_usd": 50000.00,
                "required_margin_usd": 10500.47,
                "gas_cost_usd": 0.47,
                "expected_net_profit_usd": 98.71,
                "daily_expected_net_profit_usd": 98.71,
            },
            {
                "vector_id": "V3_PEG_MINT_REDEEM",
                "display_name": "V3: Peg-Dislocation & LST/PT-YT Mint-Redeem Arb",
                "chain": "ethereum",
                "provider": "balancer_v3",
                "provider_fee_bp": 0.0,
                "channel": "private_bundle",
                "executable": True,
                "flashloan_notional_usd": 8781.05,
                "required_margin_usd": 300.00,
                "gas_cost_usd": 12.65,
                "expected_net_profit_usd": 1.16,
                "daily_expected_net_profit_usd": 2.32,
            },
            {
                "vector_id": "V4_ATOMIC_REFI_LOOP",
                "display_name": "V4: One-Tx Debt Refinancing & Leverage Loop",
                "chain": "ethereum",
                "provider": "morpho_blue",
                "provider_fee_bp": 0.0,
                "channel": "private_bundle",
                "executable": True,
                "flashloan_notional_usd": 300000.00,
                "required_margin_usd": 100000.00,
                "gas_cost_usd": 15.75,
                "expected_net_profit_usd": 5464.63,
                "daily_expected_net_profit_usd": 60.72,
            },
            {
                "vector_id": "V5_JIT_LIQUIDITY",
                "display_name": "V5: UniV4 JIT Concentrated Liquidity Provision",
                "chain": "ethereum",
                "provider": "uniswap_v4",
                "provider_fee_bp": 0.0,
                "channel": "private_bundle",
                "executable": True,
                "flashloan_notional_usd": 18000000.00,
                "required_margin_usd": 270011.20,
                "gas_cost_usd": 11.20,
                "expected_net_profit_usd": 669.82,
                "daily_expected_net_profit_usd": 2009.47,
            },
            {
                "vector_id": "V6_CROSS_DOMAIN_SOLVER",
                "display_name": "V6: Cross-Domain Flashloan + Perp Intent Solver",
                "chain": "arbitrum",
                "provider": "balancer_v3",
                "provider_fee_bp": 0.0,
                "channel": "private_bundle",
                "executable": True,
                "flashloan_notional_usd": 50000.00,
                "required_margin_usd": 13500.00,
                "gas_cost_usd": 3.86,
                "expected_net_profit_usd": 883.04,
                "daily_expected_net_profit_usd": 883.04,
            },
        ],
        "safety_gates_total": 8,
        "safety_gates_passed": 8,
        "verdict": "APPROVED_FOR_PRIVATE_SIM",
        "approved_for_private_sim": True,
        "reference_bundle_expected_net_profit_usd": 653.03,
        "reference_bundle_sandwich_extractable_usd": 0.0,
        "safety_gates": _make_8_gates(),
    }


def _make_pre_account_setup_items() -> List[Dict[str, Any]]:
    return [
        {"key": "limits", "ok": True, "label": "Limits set", "who": "owner"},
        {"key": "address", "ok": False, "label": "Account address entered", "who": "owner", "todo": "Paste mainnet address."},
        {"key": "agent", "ok": False, "label": "API wallet (agent) address entered", "who": "owner", "todo": "Create API wallet."},
        {"key": "launcher", "ok": False, "label": "Key launcher in place", "who": "owner", "todo": "Install local launcher key."},
        {"key": "clock", "ok": True, "label": "PC clock agrees with Hyperliquid's", "who": "owner"},
        {"key": "testnet", "ok": True, "label": "stack_core healthy on the testnet", "who": "system"},
        {"key": "approved", "ok": False, "label": "Owner-approved shares", "who": "owner", "todo": "Approve strategy shares."},
        {"key": "dry_run", "ok": False, "label": "Dry run passed in the last 24 h", "who": "owner", "todo": "Run dry run."},
        {"key": "armed", "ok": False, "label": "Armed by the owner", "who": "owner", "todo": "Type arming phrase."},
        {"key": "halt", "ok": True, "label": "No HALT or FLATTEN", "who": "owner"},
        {"key": "host", "ok": True, "label": "This machine has a name of its own", "who": "owner"},
        {"key": "exch_stops", "ok": True, "label": "Stops resting on the exchange", "who": "system"},
    ]


def _make_loops_7_of_8(*, mainnet_running: bool | None = None, crash_name: str | None = None) -> List[Dict[str, Any]]:
    names = [
        ("stack_testnet", "Testnet copy"),
        ("fast_watch", "5-minute limit watch"),
        ("hl_outcomes_trades", "Outcome trade feed"),
        ("hl_outcomes_record", "Outcome book recorder"),
        ("quiet_alert", "Mainnet quiet watch"),
        ("fullrate", "Full-rate quote recorder"),
        ("twin_exec", "Twin executor (paper)"),
        ("mainnet", "Mainnet loop"),
    ]
    rows: List[Dict[str, Any]] = []
    for n, lbl in names:
        if n == crash_name:
            rows.append({"name": n, "label": lbl, "running": False, "note": "stopped: its last process is gone"})
        elif n == "mainnet":
            rows.append({
                "name": n,
                "label": lbl,
                "running": mainnet_running,
                "note": "" if mainnet_running is True else "not started: opt-in (the owner starts it by hand)",
            })
        else:
            rows.append({"name": n, "label": lbl, "running": True, "note": ""})
    return rows


# --------------------------------------------------------------------------- 1. Safe prose redaction (P12 fix)
def test_redact_prose_safely_preserves_p12_and_hyphenated_english_prose():
    p12 = "Run the Meme Shield as a pure veto on all other desks first (risk-reducing and legal)"
    out = TP.redact_prose_safely(p12)
    assert out == p12
    assert "risk-reducing" in out
    assert "ri[redacted]" not in out
    assert TP.SAFE_LIVE_TRACK_SECRET_RE.search(p12) is None

    english_samples = [
        "risk-reducing and legal",
        "task-based and task-oriented pipelines",
        "desk-level and desk-monitoring controls",
        "mask-only and mask-protected viewers",
        "flask-app and flask-application gateways",
        "work-schedule and mark-to-market accounting",
        "spark-processing and disk-backed caches",
    ]
    for sample in english_samples:
        assert TP.redact_prose_safely(sample) == sample, f"Mangled normal prose: {sample}"
        assert TP.SAFE_PROSE_SECRET_STRIP_RE.search(sample) is None
        assert TP.SAFE_LIVE_TRACK_SECRET_RE.search(sample) is None


def test_redact_prose_safely_redacts_all_real_secret_formats_and_masks_evm_addresses():
    sk_proj = "sk-" + "proj-" + "AbCdEf1234567890abcd"
    sk_ant = "sk-" + "ant-" + "api03-AbCdEf1234567890"
    sk_live = "sk-" + "live-" + "1234567890abcdef12"
    pk_live = "pk_" + "live_" + "1234567890abcdef12"
    rk_test = "rk_" + "test_" + "1234567890abcdef12"
    ghp_tok = "ghp_" + "AbCdEf1234567890abcd1234"
    gh_pat = "github_pat_" + "11ABCDEF1234567890_abcdef1234"
    slack_tok = "xoxb-" + "1234567890-abcdef123456"
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    gcp_key = "AIza" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe"
    hex64_0x = "0x" + ("ab12cd34" * 8)
    hex64_bare = "fe98dc76" * 8
    bearer_tok = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload123.sig456"
    pem_block = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0\n-----END PRIVATE KEY-----"
    inline_kv = "api_key=superSecretValue999"
    evm_addr = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"

    for secret in (
        sk_proj, sk_ant, sk_live, pk_live, rk_test,
        ghp_tok, gh_pat, slack_tok, aws_key, gcp_key,
        hex64_0x, hex64_bare, bearer_tok, pem_block, inline_kv,
    ):
        msg = f"Keep risk-reducing intact while stripping {secret} safely"
        cleaned = TP.redact_prose_safely(msg)
        assert "risk-reducing" in cleaned
        assert "[redacted]" in cleaned
        assert secret not in cleaned, f"Secret leaked: {secret}"
        assert TP.SAFE_LIVE_TRACK_SECRET_RE.search(secret) is not None

    # Delimited tokens right after punctuation must still be redacted
    punct = f"({sk_proj}) key={ghp_tok} '{aws_key}'"
    cleaned_punct = TP.redact_prose_safely(punct)
    assert sk_proj not in cleaned_punct and ghp_tok not in cleaned_punct and aws_key not in cleaned_punct

    # 40-hex EVM addresses masked (not treated as 64-hex private key)
    masked = TP.redact_prose_safely(f"Vault {evm_addr} risk-reducing")
    assert evm_addr not in masked
    assert "0xA0b8…eB48" in masked
    assert "risk-reducing" in masked

    # Non-string returns empty string safely
    assert TP.redact_prose_safely(None) == ""
    assert TP.redact_prose_safely(12345) == ""


# --------------------------------------------------------------------------- 2. Mode 4 flat & nested normalizer
def test_coerce_flashloan_mev_suite_shape_handles_exact_flat_grand_main_schema():
    flat = _flat_grand_main_flashloan_payload()
    coerced = TP.coerce_flashloan_mev_suite_shape(flat)

    assert coerced["available"] is True
    assert coerced["mode"] == "DRY_RUN_PLAN_ONLY"
    assert coerced["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert coerced["live_order_capable"] is False
    assert coerced["live_execution_enabled"] is False
    assert coerced["is_live_data"] is False
    assert coerced["live_claims"] is False

    sv = coerced["safety_verifier"]
    assert sv["gates_passed"] == 8
    assert sv["gates_total"] == 8
    assert sv["gates_blocked"] == 0
    assert sv["gates_warned"] == 0
    assert sv["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert sv["approved_for_private_sim"] is True
    assert len(sv["gates"]) == 8
    assert sv["expected_net_profit_usd"] == 653.03
    assert sv["sandwich_extractable_usd"] == 0.0

    alloc = coerced["allocator_summary"]
    assert alloc["total_candidates"] == 6
    assert alloc["executable_count"] == 6
    assert alloc["allocated_count"] == 6
    assert alloc["total_expected_net_profit_usd"] == 7151.12
    assert alloc["total_daily_expected_net_profit_usd"] == 3088.02
    assert alloc["total_flashloan_notional_usd"] == 18423173.55
    assert alloc["total_margin_allocated_usd"] == 394561.67
    assert alloc["total_gas_allocated_usd"] == 46.33
    assert alloc["portfolio_capital_velocity_multiplier"] == 46.69
    assert alloc["decimal_totals"]["total_expected_net_profit_usd"] == "7151.12"
    assert alloc["decimal_totals"]["total_flashloan_notional_usd"] == "18423173.55"
    assert alloc["decimal_totals"]["total_margin_allocated_usd"] == "394561.67"

    # Drop-in compatibility with existing apex2_data._normalize_flashloan_mev_suite
    norm = A2._normalize_flashloan_mev_suite(coerced, source="grand_main_summary.json")
    assert norm["available"] is True
    assert norm["safety_verifier"]["gates_passed"] == 8
    assert norm["safety_verifier"]["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert norm["safety_verifier"]["approved_for_private_sim"] is True
    assert norm["allocator_summary"]["allocated_count"] == 6
    assert norm["allocator_summary"]["total_expected_net_profit_usd"] == 7151.12
    assert norm["allocator_summary"]["total_flashloan_notional_usd"] == 18423173.55
    assert norm["allocator_summary"]["total_margin_allocated_usd"] == 394561.67
    json.dumps(norm, allow_nan=False)


def test_coerce_flashloan_mev_suite_shape_handles_real_grand_main_builder_and_decimal_precision():
    # Real output from apex_grand_combined_main_stack._build_flashloan_mev_suite()
    real_flat = GM._build_flashloan_mev_suite()
    coerced = TP.coerce_flashloan_mev_suite_shape(real_flat)
    assert coerced["available"] is True
    assert coerced["live_order_capable"] is False
    assert coerced["safety_verifier"]["gates_passed"] == 8
    assert coerced["safety_verifier"]["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert coerced["safety_verifier"]["approved_for_private_sim"] is True
    assert coerced["allocator_summary"]["executable_count"] == 6
    assert coerced["allocator_summary"]["allocated_count"] == real_flat["allocator_summary"]["allocated_count"]
    assert coerced["allocator_summary"]["allocated_count"] >= 4
    assert coerced["allocator_summary"]["total_flashloan_notional_usd"] > 0
    assert coerced["allocator_summary"]["total_margin_allocated_usd"] > 0

    # Exact Decimal summation proof (0.1 + 0.2 == 0.30, zero binary float drift)
    tiny = _flat_grand_main_flashloan_payload()
    tiny["vectors"] = [
        {
            "vector_id": "V1_ATOMIC_DEX_ARB",
            "executable": True,
            "flashloan_notional_usd": "0.10",
            "required_margin_usd": "0.10",
            "expected_net_profit_usd": "0.10",
            "daily_expected_net_profit_usd": "0.10",
        },
        {
            "vector_id": "V2_OEV_LIQUIDATION",
            "executable": True,
            "flashloan_notional_usd": "0.20",
            "required_margin_usd": "0.20",
            "expected_net_profit_usd": "0.20",
            "daily_expected_net_profit_usd": "0.20",
        },
    ]
    out = TP.coerce_flashloan_mev_suite_shape(tiny)
    assert out["allocator_summary"]["decimal_totals"]["total_expected_net_profit_usd"] == "0.30"
    assert out["allocator_summary"]["total_expected_net_profit_usd"] == 0.3


def test_coerce_flashloan_mev_suite_shape_accepts_nested_schema_and_fails_closed_strictly():
    nested = {
        "live_order_capable": False,
        "live_execution_enabled": False,
        "is_live_data": False,
        "live_claims": False,
        "vectors": [
            {
                "vector_id": "V1_ATOMIC_DEX_ARB",
                "label": "V1 · Atomic Multi-Hop DEX Arb",
                "flashloan_notional_usd": 25000.0,
                "posted_margin_usd": 1000.0,
                "expected_net_profit_usd": 120.5,
                "daily_expected_net_profit_usd": 241.0,
                "executable": True,
                "allocated": True,
            }
        ],
        "allocator_summary": {
            "total_candidates": 1,
            "executable_count": 1,
            "allocated_count": 1,
            "total_expected_net_profit_usd": 120.5,
            "total_flashloan_notional_usd": 25000.0,
            "total_margin_allocated_usd": 1000.0,
        },
        "safety_verifier": {
            "bundle_id": "balv3_atomic_arb_001",
            "verdict": "APPROVED_FOR_PRIVATE_SIM",
            "approved_for_private_sim": True,
            "gates_passed": 8,
            "gates_total": 8,
            "gates_blocked": 0,
            "gates_warned": 0,
            "expected_net_profit_usd": 120.5,
            "sandwich_extractable_usd": 0.0,
            "max_worst_case_loss_usd": 0.0,
            "adversarial_control_blocked": True,
            "gates": _make_8_gates(),
        },
    }
    ok = TP.coerce_flashloan_mev_suite_shape(nested)
    assert ok["available"] is True
    assert ok["safety_verifier"]["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert ok["safety_verifier"]["approved_for_private_sim"] is True
    assert ok["safety_verifier"]["adversarial_control_blocked"] is True
    assert ok["allocator_summary"]["allocated_count"] == 1
    assert ok["allocator_summary"]["total_margin_allocated_usd"] == 1000.0

    # 1. Single BLOCK gate MUST force BLOCKED_UNSAFE even if top-level fraudulently claims APPROVED
    blocked = _flat_grand_main_flashloan_payload()
    blocked["safety_gates"] = _make_8_gates(override_index=0, override_fields={"status": "BLOCK", "blocker_codes": ["SANDWICH_EXCEEDED"]})
    blocked["verdict"] = "APPROVED_FOR_PRIVATE_SIM"
    blocked["approved_for_private_sim"] = True
    res_blk = TP.coerce_flashloan_mev_suite_shape(blocked)
    assert res_blk["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
    assert res_blk["safety_verifier"]["approved_for_private_sim"] is False
    assert res_blk["safety_verifier"]["gates_blocked"] == 1
    assert res_blk["safety_verifier"]["gates_passed"] == 7

    # 2. Malformed gate status MUST fail closed as BLOCKED_UNSAFE
    malformed = _flat_grand_main_flashloan_payload()
    malformed["safety_gates"] = _make_8_gates(override_index=3, override_fields={"status": "MAYBE_OK"})
    res_mal = TP.coerce_flashloan_mev_suite_shape(malformed)
    assert res_mal["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
    assert res_mal["safety_verifier"]["approved_for_private_sim"] is False
    assert res_mal["safety_verifier"]["malformed_gates"] == 1

    # 3. Duplicate gate_number spoof (8 copies of gate 1) MUST fail closed
    dup = _flat_grand_main_flashloan_payload()
    dup["safety_gates"] = [{"gate_number": 1, "gate_name": "dup_gate", "status": "PASS", "summary": "PASS"}] * 8
    res_dup = TP.coerce_flashloan_mev_suite_shape(dup)
    assert res_dup["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
    assert res_dup["safety_verifier"]["approved_for_private_sim"] is False

    # 4. Fewer than 8 gates (7 PASS) MUST fail closed
    short = _flat_grand_main_flashloan_payload()
    short["safety_gates"] = _make_8_gates()[:7]
    res_short = TP.coerce_flashloan_mev_suite_shape(short)
    assert res_short["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
    assert res_short["safety_verifier"]["approved_for_private_sim"] is False

    # 5. WARN gate produces WARN_REVIEW with approved_for_private_sim=False
    warned = _flat_grand_main_flashloan_payload()
    warned["safety_gates"] = _make_8_gates(override_index=4, override_fields={"status": "WARN"})
    res_warn = TP.coerce_flashloan_mev_suite_shape(warned)
    assert res_warn["safety_verifier"]["verdict"] == "WARN_REVIEW"
    assert res_warn["safety_verifier"]["approved_for_private_sim"] is False

    # 6. Live execution / live data / NaN / invalid payload fail closed completely
    for bad_patch, expected_status in (
        ({"live_order_capable": True}, "FAIL_CLOSED_LIVE_FLAG"),
        ({"live_execution_enabled": True}, "FAIL_CLOSED_LIVE_FLAG"),
        ({"is_live_data": True}, "FAIL_CLOSED_PROVENANCE"),
        ({"live_claims": True}, "FAIL_CLOSED_PROVENANCE"),
        ({"reference_bundle_expected_net_profit_usd": float("nan")}, "FAIL_CLOSED_NONFINITE"),
        ({"reference_bundle_expected_net_profit_usd": float("inf")}, "FAIL_CLOSED_NONFINITE"),
    ):
        tampered = {**_flat_grand_main_flashloan_payload(), **bad_patch}
        out = TP.coerce_flashloan_mev_suite_shape(tampered)
        assert out["available"] is False
        assert out["status"] == expected_status
        assert out["live_order_capable"] is False
        assert out["safety_verifier"]["verdict"] == "BLOCKED_UNSAFE"
        assert out["safety_verifier"]["approved_for_private_sim"] is False

    assert TP.coerce_flashloan_mev_suite_shape(None)["status"] == "INVALID_PAYLOAD"
    assert TP.coerce_flashloan_mev_suite_shape({"live_order_capable": False})["status"] == "EMPTY_SUITE"


# --------------------------------------------------------------------------- 3. Dynamic testnet runner helper
def test_read_active_testnet_runner_valid_missing_and_adversarial(tmp_path: Path):
    # Direct state_root (state/testnet/runner.txt via state/)
    state_dir = tmp_path / "state"
    tn_dir = state_dir / "testnet"
    tn_dir.mkdir(parents=True)
    runner_file = tn_dir / "runner.txt"
    runner_file.write_text("stack_core\r\n", encoding="utf-8")

    assert TP.read_active_testnet_runner(state_dir) == "stack_core"
    # Also accepts repo root containing state/testnet/runner.txt
    assert TP.read_active_testnet_runner(tmp_path) == "stack_core"

    # Boundary valid lengths (2 and 32 chars)
    runner_file.write_text("s1", encoding="utf-8")
    assert TP.read_active_testnet_runner(state_dir) == "s1"
    runner_file.write_text("a" * 32, encoding="utf-8")
    assert TP.read_active_testnet_runner(state_dir) == "a" * 32

    # Missing file -> safe default
    runner_file.unlink()
    assert TP.read_active_testnet_runner(state_dir) == "stack_core"
    assert TP.read_active_testnet_runner(state_dir, default="stack_best") == "stack_best"
    assert TP.read_active_testnet_runner(tmp_path / "does_not_exist") == "stack_core"
    assert TP.read_active_testnet_runner(None) == "stack_core"
    # Invalid default itself falls back safely to stack_core
    assert TP.read_active_testnet_runner(None, default="../evil") == "stack_core"

    # Injection, path traversal, uppercase, secrets, multiline, length bounds -> rejected
    bad_inputs = [
        "../etc/passwd",
        "..\\windows\\system.ini",
        "stack_core; whoami",
        "stack_core\nstack_omni",
        "STACK_CORE",
        "stack-core",
        "a",
        "a" * 33,
        "sk-proj-AbCdEf1234567890abcd",
        "C:\\Users\\secret\\runner",
        "",
        "   \n  ",
    ]
    for bad in bad_inputs:
        runner_file.write_text(bad, encoding="utf-8")
        assert TP.read_active_testnet_runner(state_dir, default="stack_core") == "stack_core", f"Accepted bad runner: {bad!r}"

    # Oversized file (>256 bytes) & invalid UTF-8 rejected
    runner_file.write_bytes(b"a" * 300)
    assert TP.read_active_testnet_runner(state_dir) == "stack_core"
    runner_file.write_bytes(b"\xff\xfe\xfd")
    assert TP.read_active_testnet_runner(state_dir) == "stack_core"

    # Symlink escape rejected when OS permits symlink creation
    outside = tmp_path / "outside_runner.txt"
    outside.write_text("stack_omni", encoding="utf-8")
    runner_file.unlink()
    try:
        runner_file.symlink_to(outside)
    except OSError:
        pass
    else:
        assert TP.read_active_testnet_runner(state_dir, default="stack_core") == "stack_core"


# --------------------------------------------------------------------------- 4. Header & venue connectivity health audit
def test_classify_setup_and_header_health_pre_account_stale_loops_and_16_sim_fixtures():
    venue_readiness = {
        "global_14_venue_connector": {
            "present": True,
            "hash_verified": True,
            "status": "VERIFIED",
            "data_origin": "local_verified",
            "is_stale": False,
            "active_venues_count": 14,
            "venues_100pct_engineering_ready": 14,
            "venues_account_connected": 0,
            "drift_hard_blocked": True,
            "mt5_demo_only": True,
            "three_plane_isolation_verified": True,
            "only_real_account_connection_remaining": True,
            "preflight_4chain": {
                "present": True,
                "status": "VERIFIED",
                "hash_verified": True,
                "engineering_checks_passed": 14,
                "engineering_checks_total": 14,
            },
        }
    }
    sim_names = [
        "multi_exec", "vol", "tca", "risk", "onchain", "licensing", "sor", "liq_squeeze",
        "sql_lake", "predictions", "prime_admin", "alpha_combiner", "regime",
        "compliance", "treasury", "funding_basis",
    ]
    snapshot = {
        "mainnet_armed": False,
        "mainnet_readiness": {"items": _make_pre_account_setup_items()},
        "loops": _make_loops_7_of_8(mainnet_running=None),
        "ops_sentinel": {"available": True, "present": True, "data_origin": "live_public", "is_stale": True, "age_s": 1420.0},
        "telemetry_spine": {"available": True, "present": True, "data_origin": "live_public", "is_stale": False, "age_s": 45.0},
        "intel_workbench": {
            "oev": {"present": True, "data_origin": "live_public", "is_stale": False, "age_s": 60.0},
            **{name: {"present": True, "data_origin": "offline_sample", "is_simulated": True, "status": "WARN"} for name in sim_names},
        },
        "alert_triage": {
            "actionable_live_count": 0,
            "actionable_live": [],
            "stale_feed_count": 1,
            "stale_feeds": [
                {"feed": "ops_sentinel", "label": "Ops sentinel", "age_s": 1420.0, "ttl_s": 900.0, "data_origin": "live_public"}
            ],
            "simulated_fixture_count": 16,
            "simulated_fixtures": [
                {"feed": name, "label": name, "severity": "WARN", "summary": "offline sample fixture", "data_origin": "offline_sample"}
                for name in sim_names
            ],
        },
    }

    report = TP.classify_setup_and_header_health(venue_readiness, snapshot)
    assert report["overall_health_verdict"] == "STALE_FEEDS_ONLY"
    # 6 setup eng + 14 venues + 14 4-chain preflight + 7 expected active loops = 41/41
    assert report["engineering_ready_count"] == 41
    assert report["engineering_ready_total"] == 41
    assert report["engineering_ready_pct"] == "100.00"
    assert report["engineering_all_green"] is True
    assert report["engineering_blockers"] == []

    # Owner actions: 6 mainnet setup steps + 14-venue external accounts (deduplicated)
    owner_ids = {item["id"] for item in report["owner_action_pending_items"]}
    assert {"setup:address", "setup:agent", "setup:launcher", "setup:approved", "setup:dry_run", "setup:armed", "venues:external_accounts"} == owner_ids
    assert all(item["who"] == "owner" for item in report["owner_action_pending_items"])

    # 1 STALE producer + exact one-command fast-public refresh fix
    assert report["stale_count"] == 1
    assert len(report["stale_producers"]) == 1
    assert report["stale_producers"][0]["producer"] == "ops_sentinel"
    assert report["stale_producers"][0]["refresh_command"] == TP.FAST_PUBLIC_REFRESH_CMD
    assert report["one_command_refresh_fix"] == TP.FAST_PUBLIC_REFRESH_CMD

    # Loops 7/8 truthfully classified as HEALTHY (mainnet is opt-in idle)
    lh = report["loops_health"]
    assert lh["status"] == "HEALTHY"
    assert lh["running_count"] == 7 and lh["total_count"] == 8
    assert lh["expected_active_count"] == 7 and lh["stopped_unexpected_count"] == 0
    assert lh["opt_in_idle_loops"] == ["mainnet"]

    # 16 SIM FIXTURES separated cleanly from live public feeds
    sfm = report["sim_fixture_modules"]
    assert sfm["quarantined_fixture_count"] == 16
    assert sfm["offline_shadow_count"] == 16
    assert sfm["live_public_count"] == 3  # ops_sentinel, telemetry_spine, oev
    assert sfm["all_quarantined_non_live"] is True
    assert all(p["panel_class"] == "OFFLINE_SHADOW_DRY_RUN" and p["is_live_emergency"] is False for p in sfm["offline_shadow_dry_run_panels"])
    assert {p["module_id"] for p in sfm["live_public_feed_panels"]} == {"ops_sentinel", "telemetry_spine", "oev"}

    # Header pills mirror exact UI badges
    hp = report["header_pills"]
    assert hp["stale_label"] == "1 STALE"
    assert hp["loops_label"] == "Loops 7/8"
    assert hp["sim_fixtures_label"] == "16 SIM FIXTURES"
    assert hp["setup_label"] == "Setup 6/12"
    json.dumps(report, allow_nan=False)

    # Clear the 1 stale feed -> HEALTHY_PRE_ACCOUNT
    snapshot_fresh = {
        **snapshot,
        "ops_sentinel": {**snapshot["ops_sentinel"], "is_stale": False, "age_s": 30.0},
        "alert_triage": {**snapshot["alert_triage"], "stale_feed_count": 0, "stale_feeds": []},
    }
    pre_ok = TP.classify_setup_and_header_health(venue_readiness, snapshot_fresh)
    assert pre_ok["overall_health_verdict"] == "HEALTHY_PRE_ACCOUNT"
    assert pre_ok["only_owner_actions_remaining"] is True
    assert pre_ok["one_command_refresh_fix"] is None


def test_classify_setup_and_header_health_live_degraded_full_stale_and_empty():
    # 1. Fully healthy live state
    all_green_items = [{**it, "ok": True} for it in _make_pre_account_setup_items()]
    live_snap = {
        "mainnet_armed": True,
        "mainnet_readiness": {"items": all_green_items},
        "loops": _make_loops_7_of_8(mainnet_running=True),
        "alert_triage": {"actionable_live_count": 0, "stale_feed_count": 0, "simulated_fixture_count": 0},
    }
    live_rep = TP.classify_setup_and_header_health(None, live_snap)
    assert live_rep["overall_health_verdict"] == "HEALTHY_LIVE"
    assert live_rep["engineering_all_green"] is True
    assert live_rep["owner_action_pending_items"] == []
    assert live_rep["stale_producers"] == []
    assert live_rep["one_command_refresh_fix"] is None
    assert live_rep["header_pills"]["loops_label"] == "Loops 8/8"
    assert live_rep["header_pills"]["setup_label"] == "Setup 12/12"

    # 2. Genuine engineering failure (crashed loop + Drift guard breach + system check red)
    broken_items = [
        {**it, "ok": False, "detail": "testnet runner crashed"} if it["key"] == "testnet" else it
        for it in _make_pre_account_setup_items()
    ]
    bad_vr = {
        "global_14_venue_connector": {
            "present": True,
            "hash_verified": True,
            "status": "GUARD_BREACH",
            "active_venues_count": 14,
            "venues_100pct_engineering_ready": 12,
            "drift_hard_blocked": False,
        }
    }
    bad_snap = {
        "mainnet_readiness": {"items": broken_items},
        "loops": _make_loops_7_of_8(mainnet_running=None, crash_name="stack_testnet"),
    }
    deg = TP.classify_setup_and_header_health(bad_vr, bad_snap)
    assert deg["overall_health_verdict"] == "ENGINEERING_ACTION_NEEDED"
    assert deg["engineering_all_green"] is False
    assert deg["loops_health"]["status"] == "DEGRADED"
    assert deg["loops_health"]["stopped_loops"] == ["stack_testnet"]
    blocker_ids = {b["id"] for b in deg["engineering_blockers"]}
    assert "setup:testnet" in blocker_ids
    assert "loop:stack_testnet" in blocker_ids
    assert "connector:integrity" in blocker_ids

    # 3. Stale 14-venue connector requires FULL_MASTER_REFRESH_CMD
    stale_conn = {
        "global_14_venue_connector": {
            "present": True,
            "hash_verified": True,
            "status": "VERIFIED_STALE",
            "is_stale": True,
            "age_s": 25000.0,
            "active_venues_count": 14,
            "venues_100pct_engineering_ready": 14,
            "venues_account_connected": 0,
            "drift_hard_blocked": True,
            "mt5_demo_only": True,
            "three_plane_isolation_verified": True,
        }
    }
    stale_full = TP.classify_setup_and_header_health(stale_conn, {})
    assert stale_full["overall_health_verdict"] == "STALE_FEEDS_ONLY"
    assert stale_full["one_command_refresh_fix"] == TP.FULL_MASTER_REFRESH_CMD
    assert stale_full["stale_producers"][0]["producer"] == "global_14_venue_connector"

    # 4. Empty / None fails closed as UNAVAILABLE
    empty = TP.classify_setup_and_header_health(None, None)
    assert empty["overall_health_verdict"] == "UNAVAILABLE"
    assert empty["engineering_ready_count"] == 0 and empty["engineering_ready_total"] == 0
    assert empty["engineering_all_green"] is False
    json.dumps(empty, allow_nan=False)


# --------------------------------------------------------------------------- 5. Additive venue_connectivity & cockpit_data health
def test_venue_connectivity_setup_readiness_breakdown_and_cockpit_stale_fixture_metadata():
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    vc_payload = VC.build_venue_connectivity_payload(
        root=ROOT,
        desk_summary={
            "mainnet_armed": False,
            "mainnet_readiness": {"green": 6, "total": 12, "need_you": 6, "ready": False},
        },
        now=now,
    )
    sb = vc_payload["setup_readiness_breakdown"]
    assert sb["setup_green"] == 6
    assert sb["setup_total"] == 12
    assert sb["setup_engineering_passed"] == 6
    assert sb["setup_engineering_total"] == 6
    assert sb["setup_owner_pending"] == 6
    assert sb["mainnet_armed"] is False
    assert sb["only_owner_account_actions_remaining"] is True
    assert "Setup 6/12" in sb["plain_english"]
    json.dumps(vc_payload, allow_nan=False)

    # Cockpit narrator flags stale/simulated sources honestly while separating quarantined background fixtures
    base_good = {
        "gross": 1.2,
        "net": 0.05,
        "margin_util_pct": 22.0,
        "carry_ann_pct": 14.0,
        "max_dd_pct": 3.0,
        "sharpe": 1.9,
        "sharpe_window_days": 90,
        "halt_state": "ACTIVE",
        "book_status": "LIVE",
    }
    clean = CD.explain_portfolio_plain_english({**base_good, "simulated_fixture_count": 16})
    assert clean["health_grade"] == "A+"
    assert clean["data_quality_flags"] == []
    assert clean["telemetry_health"]["quarantined_fixtures_separated"] is True
    assert clean["telemetry_health"]["simulated_fixture_count"] == 16
    assert clean["telemetry_health"]["live_telemetry_verified"] is True

    stale = CD.explain_portfolio_plain_english({**base_good, "is_stale": True, "stale_feed_count": 1})
    assert "STALE_FEED_SNAPSHOT" in stale["data_quality_flags"]
    assert stale["health_score"] <= CD.FLAGGED_SCORE_CAP
    assert stale["telemetry_health"]["is_stale"] is True
    assert stale["telemetry_health"]["live_telemetry_verified"] is False

    sim_src = CD.explain_portfolio_plain_english({**base_good, "is_simulated": True, "data_origin": "offline_sample"})
    assert "SIMULATED_FIXTURE_SOURCE" in sim_src["data_quality_flags"]
    assert sim_src["health_score"] <= CD.FLAGGED_SCORE_CAP
    assert sim_src["telemetry_health"]["is_simulated"] is True
    assert sim_src["telemetry_health"]["live_telemetry_verified"] is False


# --------------------------------------------------------------------------- 6. AST purity & live-reachability safety
def test_w50_truth_patches_is_pure_stdlib_and_safe_for_data_py_import():
    src = W50_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            assert node.module.split(".")[0] in allowed, f"Non-stdlib from-import: {node.module}"
    # No top-level LIVE_ORDER_CAPABLE / EXECUTION_MODE so live-reachable data.py can import it cleanly
    live_cap, exec_mode = LR._top_level_flags(tree)
    assert live_cap is None and exec_mode is None

    # Simulate Capstone Integrator importing w50_truth_patches from live-reachable apex/app/data.py
    data_src = (ROOT / "apex" / "app" / "data.py").read_text(encoding="utf-8")
    violations = LR.audit_live_lab_boundary(
        ROOT,
        overrides={"apex/app/data.py": "from apex.app import w50_truth_patches\n" + data_src},
    )
    assert violations == [], f"Importing w50_truth_patches into data.py broke live/lab boundary: {violations}"
