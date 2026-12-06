"""W67 Pure Lane A: EARN-3 gas-cap template invariants, EARN-1 deterministic profit gate & anti-starvation,
and SPEED-8 non-signing native kernel activeEngine reporting.

Offline only: uses FakeFleetLauncher, tmp_path, and local Node subprocesses. Zero network, zero keys, zero arming.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

import apex.stage1_dry_run_soak as soak

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")
GAS_VAR = "APEX_MAX_GAS_" + "GWEI"
ARM_KEY_RE = re.compile(r"(?:_ARMED|_OPT_IN|_ALLOW_LIVE)$")
CLEAN_ENV = {"PATH": "/usr/bin", "APEX_FLEET_LIVE_ARMED": "0"}


class Clock:
    def __init__(self, start_ms: int = 1_796_000_000_000):
        self.ms = start_ms

    def __call__(self) -> int:
        return self.ms

    def sleep(self, s: float) -> None:
        self.ms += int(s * 1000) or 1000


def _parse_env(path: Path) -> list[tuple[int, str, str]]:
    out = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", s)
        assert m, f"{path.name}:{i} is not KEY=VALUE"
        out.append((i, m.group(1), m.group(2).strip()))
    return out


def _run_soak_fixture(
    tmp_path: Path,
    *,
    plan: str = "tokyo-v3",
    duration_s: int = 120,
    interval_s: int = 10,
    fake_fleet: bool = True,
    scenario: dict | None = None,
    require_profit_gate: bool = False,
    quiet_market_waivers: dict | None = None,
    profit_gates: dict | None = None,
):
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    cfg = soak.RunConfig(
        root=root,
        plan=plan,
        run_dir=tmp_path / f"run_{plan}",
        duration_s=duration_s,
        interval_s=interval_s,
        fake_fleet=fake_fleet,
        require_profit_gate=require_profit_gate,
        quiet_market_waivers=quiet_market_waivers,
        profit_gates=profit_gates,
    )
    return soak.run_soak(
        cfg,
        env=dict(CLEAN_ENV),
        launcher=soak.FakeFleetLauncher(root, plan, scenario),
        clock_ms=clock,
        sleep=clock.sleep,
        preflight_overrides={"build": False, "free_bytes": 10 << 30},
        say=lambda _m: None,
    )


# ------------------------------------------------------------------------------------------------ EARN-3 templates
def test_earn3_stage1_templates_never_set_2gwei_and_document_500gwei_ceiling():
    templates = [
        ROOT / "deploy" / "env_templates" / "stage1_7_tokyo.env.example",
        ROOT / "deploy" / ".env.example",
    ]
    for tpl in templates:
        text = tpl.read_text(encoding="utf-8")
        # W65 truth invariant preserved: deploy/ never declares the dead gas-cap variable (read only from mev_bot/.env).
        assert GAS_VAR not in text, tpl.name
        assert "=2.0" not in text, tpl.name
        # EARN-3 counterfactual & dynamic bidding bounds clearly documented for the owner.
        for needle in (
            "OWNER decision",
            "mev_bot/.env",
            "500 gwei",
            "priorityBid()",
            "APEX_MAX_PRIORITY_SPEND_USD",
            "APEX_MAX_DAILY_PRIORITY_SPEND_USD",
            "$75/h",
        ):
            assert needle in text, (tpl.name, needle)
        # Every arming / opt-in / allow-live pin stays strictly 0.
        entries = _parse_env(tpl)
        arm = [(ln, k, v) for ln, k, v in entries if ARM_KEY_RE.search(k)]
        assert len(arm) >= 15, tpl.name
        assert all(v == "0" for _, _, v in arm), [(ln, k, v) for ln, k, v in arm if v != "0"]

    tokyo_vals = {k: v for _, k, v in _parse_env(templates[0])}
    assert tokyo_vals["APEX_MAINNET_MODE"] == "PAPER_SHADOW"

    # Read-only verification that mev_bot's real config source ships the 500 gwei default.
    mev_env = (ROOT / "mev_bot" / "env.example").read_text(encoding="utf-8")
    assert f"{GAS_VAR}=500" in mev_env
    keeper_src = (ROOT / "mev_bot" / "keeper_engine.mjs").read_text(encoding="utf-8")
    assert f'num("{GAS_VAR}", 500,' in keeper_src


# ------------------------------------------------------------------------------------------------ EARN-1 profit gate
def test_earn1_profit_gate_starved_returns_exact_decimal_zeros():
    res = soak.evaluate_profit_gate(
        [],
        [],
        latency_blocks=1,
        max_gas_gwei=Decimal("500"),
        monthly_infra_usd=Decimal("70"),
    )
    assert res["schema"] == soak.PROFIT_GATE_SCHEMA
    assert res["verdict"] == soak.PROFIT_GATE_STARVED
    assert res["arm_eligible"] is False
    assert res["total_opportunities"] == 0
    assert res["would_have_won_count"] == 0
    assert res["win_rate"] == Decimal("0.0000")
    assert res["captured_net_usd"] == Decimal("0.000000")
    assert res["annualized_or_monthly_net_usd"] == Decimal("0.000000")
    assert res["covers_infra_cost"] is False
    assert all(
        isinstance(res[k], Decimal)
        for k in ("win_rate", "captured_net_usd", "annualized_or_monthly_net_usd", "monthly_net_usd", "annualized_net_usd")
    )


def test_earn1_profit_gate_reproduces_earn3_2gwei_vs_500gwei_counterfactual():
    candidates = [
        {
            "opportunity_id": "hl-1",
            "seen_block": 1000,
            "base_fee_gwei": Decimal("2.13"),
            "our_bid_gwei": Decimal("50"),
            "sim_net_usd": Decimal("500.25"),
        },
        {
            "opportunity_id": "hl-2",
            "seen_block": 2000,
            "base_fee_gwei": Decimal("1.61"),
            "our_bid_gwei": Decimal("40"),
            "sim_net_usd": Decimal("620.50"),
        },
        {
            "opportunity_id": "hl-3",
            "seen_block": 3000,
            "base_fee_gwei": Decimal("2.50"),
            "our_bid_gwei": Decimal("80"),
            "sim_net_usd": Decimal("379.25"),
        },
    ]
    winners = [
        {"opportunity_id": "hl-1", "winner_block": 1001, "base_fee_gwei": Decimal("2.13"), "winner_priority_gwei": Decimal("4.4")},
        {"opportunity_id": "hl-2", "winner_block": 2001, "base_fee_gwei": Decimal("1.61"), "winner_priority_gwei": Decimal("4.1")},
        {"opportunity_id": "hl-3", "winner_block": 3001, "base_fee_gwei": Decimal("2.50"), "winner_priority_gwei": Decimal("12.0")},
    ]

    at_2 = soak.evaluate_profit_gate(
        candidates,
        winners,
        latency_blocks=1,
        max_gas_gwei=Decimal("2.0"),
        monthly_infra_usd=Decimal("70"),
    )
    assert at_2["verdict"] == soak.PROFIT_GATE_FAIL
    assert at_2["arm_eligible"] is False
    assert at_2["total_opportunities"] == 3
    assert at_2["would_have_won_count"] == 0
    assert at_2["captured_net_usd"] == Decimal("0.000000")
    assert at_2["covers_infra_cost"] is False
    # hl-1 & hl-3 base fee > 2.0 gwei -> SKIPPED_GAS_CAP; hl-2 headroom 0.39 <= 4.1 -> LOST_ON_BID
    assert at_2["outcome_counts"] == {soak.OUTCOME_SKIPPED_GAS_CAP: 2, soak.OUTCOME_LOST_ON_BID: 1}

    at_500 = soak.evaluate_profit_gate(
        candidates,
        winners,
        latency_blocks=1,
        max_gas_gwei=Decimal("500"),
        monthly_infra_usd=Decimal("70"),
    )
    assert at_500["verdict"] == soak.PROFIT_GATE_PASS
    assert at_500["arm_eligible"] is True
    assert at_500["total_opportunities"] == 3
    assert at_500["would_have_won_count"] == 3
    assert at_500["win_rate"] == Decimal("1.0000")
    assert at_500["captured_net_usd"] == Decimal("1500.000000")
    assert at_500["annualized_or_monthly_net_usd"] == Decimal("45000.000000")
    assert at_500["covers_infra_cost"] is True
    assert at_500["outcome_counts"] == {soak.OUTCOME_WIN_ON_BID: 3}


def test_earn1_profit_gate_outcomes_dedupe_infra_and_fail_closed():
    candidates = [
        # Duplicate sightings of op-win-first across two blocks: must collapse to earliest seen_block=100 (never 2x count)
        {"opportunity_id": "op-win-first", "seen_block": 102, "base_fee_gwei": "1", "our_bid_gwei": "5", "sim_net_usd": "10.00"},
        {"opportunity_id": "op-win-first", "seen_block": 100, "base_fee_gwei": "1", "our_bid_gwei": "5", "sim_net_usd": "10.00"},
        # Same-block oracle push: seen_block=200, winner_block=200, latency=1 -> LOST_TAKEN_BEFORE_WE_SAW_IT
        {"opportunity_id": "op-same-block", "seen_block": 200, "base_fee_gwei": "1", "our_bid_gwei": "100", "sim_net_usd": "500.00"},
        # Too slow: seen=300, latency=2 -> land=302 > winner=301
        {"opportunity_id": "op-too-slow", "seen_block": 300, "base_fee_gwei": "1", "our_bid_gwei": "100", "sim_net_usd": "50.00"},
        # Exact bid tie at same block fails closed -> LOST_ON_BID
        {"opportunity_id": "op-tie", "seen_block": 400, "base_fee_gwei": "1", "our_bid_gwei": "10", "sim_net_usd": "20.00"},
        # Unmatched candidate fails closed -> NOT_TAKEN_IN_HORIZON
        {"opportunity_id": "op-unmatched", "seen_block": 500, "base_fee_gwei": "1", "our_bid_gwei": "10", "sim_net_usd": "20.00"},
        # Non-finite / NaN net USD fails closed -> UNPROFITABLE
        {"opportunity_id": "op-nan", "seen_block": 600, "base_fee_gwei": "1", "our_bid_gwei": "10", "sim_net_usd": "NaN"},
    ]
    winners = {
        "op-win-first": {"winner_block": 105, "base_fee_gwei": "1", "winner_priority_gwei": "50"},
        "op-same-block": {"winner_block": 200, "base_fee_gwei": "1", "winner_priority_gwei": "1"},
        "op-too-slow": {"winner_block": 301, "base_fee_gwei": "1", "winner_priority_gwei": "1"},
        "op-tie": {"winner_block": 402, "base_fee_gwei": "1", "winner_priority_gwei": "10"},
        "op-nan": {"winner_block": 610, "base_fee_gwei": "1", "winner_priority_gwei": "1"},
    }

    # Over 1 day, winning $10/d = $300/mo: fails against $400/mo infra, passes against $250/mo infra.
    fail_infra = soak.evaluate_profit_gate(
        candidates,
        winners,
        latency_blocks=2,
        max_gas_gwei=Decimal("500"),
        monthly_infra_usd=Decimal("400"),
    )
    assert fail_infra["raw_candidates_count"] == 7
    assert fail_infra["duplicate_candidates_collapsed"] == 1
    assert fail_infra["total_opportunities"] == 6
    assert fail_infra["would_have_won_count"] == 1
    assert fail_infra["captured_net_usd"] == Decimal("10.000000")
    assert fail_infra["annualized_or_monthly_net_usd"] == Decimal("300.000000")
    assert fail_infra["covers_infra_cost"] is False
    assert fail_infra["verdict"] == soak.PROFIT_GATE_FAIL
    assert fail_infra["outcome_counts"] == {
        soak.OUTCOME_LOST_ON_BID: 1,
        soak.OUTCOME_LOST_TAKEN_BEFORE_SEEN: 1,
        soak.OUTCOME_LOST_TOO_SLOW: 1,
        soak.OUTCOME_NOT_TAKEN_IN_HORIZON: 1,
        soak.OUTCOME_UNPROFITABLE: 1,
        soak.OUTCOME_WIN_FIRST: 1,
    }

    pass_infra = soak.evaluate_profit_gate(
        candidates,
        winners,
        latency_blocks=2,
        max_gas_gwei=Decimal("500"),
        monthly_infra_usd=Decimal("250"),
    )
    assert pass_infra["covers_infra_cost"] is True
    assert pass_infra["verdict"] == soak.PROFIT_GATE_PASS
    assert pass_infra["arm_eligible"] is True

    # Invalid parameters fail closed with ValueError.
    with pytest.raises(ValueError):
        soak.evaluate_profit_gate([], [], latency_blocks=-1, max_gas_gwei=Decimal("500"), monthly_infra_usd=Decimal("70"))
    with pytest.raises(ValueError):
        soak.evaluate_profit_gate([], [], latency_blocks=1, max_gas_gwei=Decimal("NaN"), monthly_infra_usd=Decimal("70"))
    with pytest.raises(ValueError):
        soak.evaluate_profit_gate([], [], latency_blocks=1, max_gas_gwei=Decimal("0"), monthly_infra_usd=Decimal("70"))
    with pytest.raises(ValueError):
        soak.evaluate_profit_gate([], [], latency_blocks=1, max_gas_gwei=Decimal("500"), monthly_infra_usd=Decimal("-1"))


# ------------------------------------------------------------------------------------------------ EARN-1 anti-starvation
def test_earn1_all_quiet_soak_flags_starved_blocks_arming_and_fails_when_strict(tmp_path):
    all_sleeves = list(soak.PLANS["tokyo-v3"]["sleeves"])
    # 1. Default mode: keeps V_WARN / EXIT_OK for backward compatibility, but flags every sleeve OPPORTUNITY_STARVED
    #    with arm_eligible=False and blocks merge_reports arming review.
    code, rep = _run_soak_fixture(
        tmp_path / "default_quiet",
        plan="tokyo-v3",
        duration_s=86_400,
        interval_s=600,
        fake_fleet=False,
        scenario={"quiet": all_sleeves},
    )
    assert code == soak.EXIT_OK and rep["verdict"] == soak.V_WARN
    assert rep["starved_sleeves"] == sorted(all_sleeves)
    assert rep["all_sleeves_arm_eligible"] is False
    for sid in all_sleeves:
        sl = rep["sleeves"][sid]
        assert sl["opportunity_starved"] is True
        assert sl["arm_eligible"] is False
        assert soak.OPPORTUNITY_STARVED in sl["arm_block_reasons"]
        opp_gate = next(g for g in sl["gates"] if g["gate"] == "opportunity_visibility")
        assert opp_gate["status"] == soak.WARN
        assert soak.OPPORTUNITY_STARVED in opp_gate["note"]

    # Merging an all-quiet 24h Tokyo soak + clean EU soak MUST block owner arming review.
    _, eu_rep = _run_soak_fixture(
        tmp_path / "eu_clean",
        plan="eu-solana",
        duration_s=86_400,
        interval_s=600,
        fake_fleet=False,
    )
    mx = soak.merge_reports([rep, eu_rep])
    assert mx["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is False
    assert set(all_sleeves) <= set(mx["arming_paths"]["v3_path"]["blocking_sleeves"])
    assert mx["stage1_all_14_arm_eligible"] is False

    # 2. Strict mode (--require-profit-gate): unwaived starved sleeves FAIL with exit 1!
    strict_code, strict_rep = _run_soak_fixture(
        tmp_path / "strict_quiet",
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        scenario={"quiet": ["sol_jito_bot"]},
        require_profit_gate=True,
    )
    assert strict_code == soak.EXIT_FAILED and strict_rep["verdict"] == soak.V_FAIL
    assert strict_rep["sleeve_verdicts"]["sol_jito_bot"] == soak.V_FAIL
    assert strict_rep["sleeves"]["sol_jito_bot"]["arm_eligible"] is False
    opp_gate = next(g for g in strict_rep["sleeves"]["sol_jito_bot"]["gates"] if g["gate"] == "opportunity_visibility")
    assert opp_gate["status"] == soak.FAIL

    # 3. Valid owner-signed quiet_market_waivers entry waives only the named sleeve.
    valid_waivers = {
        "sol_jito_bot": {
            "signed_by": "owner",
            "signed_utc": "2026-12-06T00:00:00Z",
            "expires_utc": "2030-01-01T00:00:00Z",
            "reason": "quiet weekend liquidity",
            "waiver_id": "W67-QMW-001",
        }
    }
    waived_code, waived_rep = _run_soak_fixture(
        tmp_path / "waived_quiet",
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        scenario={"quiet": ["sol_jito_bot"]},
        require_profit_gate=True,
        quiet_market_waivers=valid_waivers,
    )
    assert waived_code == soak.EXIT_OK and waived_rep["verdict"] == soak.V_WARN
    assert waived_rep["quiet_market_waivers_applied"] == ["sol_jito_bot"]
    assert waived_rep["sleeves"]["sol_jito_bot"]["arm_eligible"] is True
    assert waived_rep["sleeves"]["sol_jito_bot"]["quiet_market_waiver"]["signed_by"] == "owner"

    # 4. Unsigned / blank / expired waivers fail closed (arm_eligible stays False).
    bad_waivers = {
        "sol_jito_bot": {"signed_by": "", "signed_utc": "2026-12-06T00:00:00Z", "reason": "blank signer"},
        "meme_jito_bot": {"signed_by": "owner", "signed_utc": "2020-01-01T00:00:00Z", "expires_utc": "2020-01-02T00:00:00Z", "reason": "expired"},
    }
    bad_code, bad_rep = _run_soak_fixture(
        tmp_path / "bad_waiver",
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        scenario={"quiet": ["sol_jito_bot", "meme_jito_bot"]},
        require_profit_gate=True,
        quiet_market_waivers=bad_waivers,
    )
    assert bad_code == soak.EXIT_FAILED
    assert bad_rep["quiet_market_waivers_applied"] == []
    assert bad_rep["sleeves"]["sol_jito_bot"]["arm_eligible"] is False
    assert bad_rep["sleeves"]["meme_jito_bot"]["arm_eligible"] is False


def test_earn1_cli_require_profit_gate_and_invalid_waiver_file(tmp_path):
    bad_file = tmp_path / "bad_waivers.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    rc = soak.main(
        ["run", "--plan", "eu-solana", "--fake-fleet", "--duration-s", "10", "--interval-s", "5",
         "--run-dir", str(tmp_path / "r1"), "--quiet-market-waivers", str(bad_file)],
        env=dict(CLEAN_ENV),
    )
    assert rc == soak.EXIT_REFUSED

    # Evaluate an already-recorded quiet run with --require-profit-gate -> EXIT_FAILED.
    run_dir = tmp_path / "quiet_eval"
    code, _ = _run_soak_fixture(
        run_dir,
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        scenario={"quiet": ["sol_jito_bot"]},
    )
    assert code == soak.EXIT_OK
    rc_strict = soak.main(["evaluate", str(run_dir / "run_eu-solana"), "--require-profit-gate"])
    assert rc_strict == soak.EXIT_FAILED

    # Profit gate attached to evaluate(): PROFIT_GATE_FAIL blocks arm_eligible and fails under require_profit_gate=True.
    failing_pg = soak.evaluate_profit_gate(
        [{"opportunity_id": "x1", "seen_block": 100, "base_fee_gwei": "2.5", "our_bid_gwei": "5", "sim_net_usd": "100"}],
        [{"opportunity_id": "x1", "winner_block": 101, "base_fee_gwei": "2.5", "winner_priority_gwei": "4"}],
        latency_blocks=1,
        max_gas_gwei=Decimal("2.0"),
        monthly_infra_usd=Decimal("70"),
    )
    assert failing_pg["verdict"] == soak.PROFIT_GATE_FAIL
    _, pg_rep = _run_soak_fixture(
        tmp_path / "pg_fail_default",
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        profit_gates={"sol_jito_bot": failing_pg},
    )
    assert pg_rep["sleeves"]["sol_jito_bot"]["arm_eligible"] is False
    assert soak.PROFIT_GATE_FAIL in pg_rep["sleeves"]["sol_jito_bot"]["arm_block_reasons"]
    pg_code, pg_strict = _run_soak_fixture(
        tmp_path / "pg_fail_strict",
        plan="eu-solana",
        duration_s=60,
        interval_s=5,
        fake_fleet=True,
        require_profit_gate=True,
        profit_gates={"sol_jito_bot": failing_pg},
    )
    assert pg_code == soak.EXIT_FAILED and pg_strict["sleeve_verdicts"]["sol_jito_bot"] == soak.V_FAIL


# ------------------------------------------------------------------------------------------------ SPEED-8 Lane A kernels
@needs_node
def test_speed8_lane_a_native_kernels_expose_active_engine_and_ignore_unrelated_armed_flags():
    script = """
import assert from "node:assert/strict";
import * as hc from "./hypercore_evm_arb/native_hypercore_kernel.mjs";
import * as pga from "./pga_gas_optimizer/native_pga_kernel.mjs";
import * as pgaRun from "./pga_gas_optimizer/pga_runner.mjs";

const E18 = 10n ** 18n;
const unrelatedArmed = {
  APEX_FLEET_LIVE_ARMED: "1",
  APEX_MEV_LIVE_ARMED: "1",
  KEEPER_LIVE_ARMED: "1",
  SOL_JITO_LIVE_ARMED: "1",
};

// 1. HyperCore kernel loads verified native addon even with unrelated armed flags set, and exposes activeEngine
const hcGood = await hc.loadNativeHypercoreKernel({
  env: { ...unrelatedArmed, HYPERCORE_ARB_LIVE_ARMED: "0" },
  importFn: async () => ({
    nativeLoaded: true,
    fleet_kernels_contract: () => hc.FLEET_KERNELS_CONTRACT,
    mc_hypercore_evm_arb_quote: (inp) => hc.mcHypercoreEvmArbQuoteTwin(inp),
  }),
  force: true,
});
assert.equal(hcGood.nativeLoaded, true);
assert.equal(hcGood.startupParityVerified, true);
assert.equal(hcGood.activeEngine, "native_rust_napi");
assert.equal(hc.nativeHypercoreKernelStatus().activeEngine, "native_rust_napi");
const hcQuoteNative = hc.quoteHypercoreEvmArb({
  size_e18: 1000n * E18, core_px_e18: 25n * E18 + E18 / 10n, evm_px_e18: 25n * E18, buy_on_evm: true,
  core_fee_ppm: 450n, slippage_bps: 5n, gas_cost_wei: 600_000_000_000_000n, hype_px_e18: 25n * E18,
  min_profit_usd_e6: 5_000_000n, now_ms: 1_700_000_000_500n, core_quote_ms: 1_700_000_000_400n,
  evm_quote_ms: 1_700_000_000_300n, hype_px_ms: 1_700_000_000_000n, max_quote_age_ms: 1000n,
});
assert.equal(hcQuoteNative.engine, "rust_napi");

// Parity mismatch falls back cleanly to js_twin
const hcBad = await hc.loadNativeHypercoreKernel({
  env: { ...unrelatedArmed, HYPERCORE_ARB_LIVE_ARMED: "0" },
  importFn: async () => ({
    nativeLoaded: true,
    fleet_kernels_contract: () => hc.FLEET_KERNELS_CONTRACT,
    mc_hypercore_evm_arb_quote: (inp) => ({ ...hc.mcHypercoreEvmArbQuoteTwin(inp), fees_usd_e6: 0n }),
  }),
  force: true,
});
assert.equal(hcBad.nativeLoaded, false);
assert.equal(hcBad.reason, "NAPI_PARITY_MISMATCH");
assert.equal(hcBad.activeEngine, "js_twin");

// 2. PGA kernel loads verified native addon with unrelated armed flags, exposes activeEngine, and advisory reports it
const pgaGood = await pga.loadNativePgaKernel({
  env: { ...unrelatedArmed, PGA_LIVE_ARMED: "0" },
  importFn: async () => ({
    nativeLoaded: true,
    fleet_kernels_contract: () => pga.FLEET_KERNELS_CONTRACT,
    mc_pga_nash_tip_wei: (...args) => pga.mcPgaNashTipWeiTwin(...args),
  }),
  force: true,
});
assert.equal(pgaGood.nativeLoaded, true);
assert.equal(pgaGood.startupParityVerified, true);
assert.equal(pgaGood.activeEngine, "native_rust_napi");
assert.equal(pga.nativePgaKernelStatus().activeEngine, "native_rust_napi");
const pgaQuoteNative = pga.solvePgaNashTipWei(E18, E18 / 100n, 3n, 10_000n, 9_000n);
assert.equal(pgaQuoteNative.engine, "rust_napi");

const advNative = pgaRun.buildAdvisory({ mode: "live", nowMs: 1_796_000_000_000, ttlMs: 5000, chains: [] });
assert.equal(advNative.nativePgaKernel.activeEngine, "native_rust_napi");
assert.equal(pgaRun.verifyAdvisory(advNative), true);

const pgaOff = await pga.loadNativePgaKernel({
  env: { ...unrelatedArmed, PGA_LIVE_ARMED: "0", APEX_NAPI_DISABLE: "1" },
  force: true,
});
assert.equal(pgaOff.activeEngine, "js_twin");
const advJs = pgaRun.buildAdvisory({ mode: "live", nowMs: 1_796_000_000_000, ttlMs: 5000, chains: [] });
assert.equal(advJs.nativePgaKernel.activeEngine, "js_twin");

console.log("SPEED8_LANE_A_OK");
"""
    env = {
        **os.environ,
        "APEX_FLEET_LIVE_ARMED": "1",
        "APEX_MEV_LIVE_ARMED": "1",
        "HYPERCORE_ARB_LIVE_ARMED": "0",
        "PGA_LIVE_ARMED": "0",
    }
    proc = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "SPEED8_LANE_A_OK" in proc.stdout


def test_speed8_soak_extracts_and_reports_active_engine():
    hc_status = {"liveArmed": False, "nativeHypercoreKernel": {"activeEngine": "native_rust_napi", "engine": "rust_napi"}}
    pga_status = {"armed": False, "nativePgaKernel": {"activeEngine": "js_twin", "engine": "js_twin"}}
    assert soak.extract_metrics(soak.SLEEVE_BY_ID["hypercore_evm_arb"], hc_status)["active_engine"] == "native_rust_napi"
    assert soak.extract_metrics(soak.SLEEVE_BY_ID["pga_gas_optimizer"], pga_status)["active_engine"] == "js_twin"

    samples = [
        {
            "schema": soak.SAMPLE_SCHEMA,
            "seq": i,
            "t_ms": 1_796_000_000_000 + i * 60_000,
            "plan": "tokyo-v3",
            "armed_violations": [],
            "supervisor": {"fresh": True, "global_halt": False},
            "sleeves": {
                "hypercore_evm_arb": {
                    "state": "RUNNING",
                    "status_file": "OK",
                    "status_fresh": True,
                    "fingerprint": f"hc-{i}",
                    "opportunities": 2,
                    "candidates_evaluated": 2,
                    "plans_accepted": 2,
                    "active_engine": "native_rust_napi",
                },
                "pga_gas_optimizer": {
                    "state": "RUNNING",
                    "status_file": "OK",
                    "status_fresh": True,
                    "fingerprint": f"pga-{i}",
                    "opportunities": 1,
                    "candidates_evaluated": 1,
                    "plans_accepted": 1,
                    "active_engine": "js_twin",
                },
            },
        }
        for i in range(6)
    ]
    hc_eval = soak.evaluate_sleeve("hypercore_evm_arb", samples, 300, 60, soak.Thresholds().scaled(300))
    pga_eval = soak.evaluate_sleeve("pga_gas_optimizer", samples, 300, 60, soak.Thresholds().scaled(300))
    assert hc_eval["metrics"]["active_engine"] == "native_rust_napi"
    assert pga_eval["metrics"]["active_engine"] == "js_twin"
    rep = soak.evaluate(samples, "tokyo-v3", interval_s=60, thresholds=soak.Thresholds().scaled(300), meta={"fake_fleet": True})
    assert rep["active_engines"]["hypercore_evm_arb"] == "native_rust_napi"
    assert rep["active_engines"]["pga_gas_optimizer"] == "js_twin"
    md = soak.render_markdown(rep)
    assert "native_rust_napi" in md and "js_twin" in md
