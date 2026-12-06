"""Wave 43-B (pure Lane A): H3/H4 feasibility memo, TWAP-Follow and Depeg-With-Redemption specs, CI Lock #3.

What this pins, and why:

* The three new `docs/pending/*.md` files exist, are viewer-safe (no secrets, no 0x addresses, no host paths), and
  every number they quote from code (toxic-flow thresholds, locked Intafaced fees, flow-calendar defaults) is
  checked against the code itself, so a later edit to a constant makes the memo fail loudly instead of going stale.
* The arithmetic in the memo and the specs (break-even tables, filter recall, HIP-3 hurdle, DSR benchmark) is
  recomputed here from first principles with exact decimals.
* The two scorers the specs describe (`evaluate_twap_follow`, `evaluate_depeg_redemption`) really behave as written.
* The executable gate runner is read-only, lists only suites that exist, and its static mode runs clean.
* The workflow patch in `docs/pending/CI_LOCK_3_WORKFLOW_PATCH.md` applies to the current files (or is already
  applied) and leaves the required check name untouched.
* Protected files (`docs/HL_EDGE.md`, `apex/trials.py`, `.github/`, `apex/live/`) are not edited by this wave.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import math
import re
import shutil
import subprocess
import sys
import decimal
from decimal import Decimal as D
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "pending"
MEMO = DOCS / "H3_H4_MM_AND_OWN_VENUE_FEASIBILITY_MEMO.md"
SPECS = DOCS / "TWAP_FOLLOW_AND_DEPEG_REDEMPTION_SPECS.md"
PATCH = DOCS / "CI_LOCK_3_WORKFLOW_PATCH.md"
REPORT = DOCS / "alpha_genesis_wave31_discoveries.md"
RUNNER = ROOT / "scripts" / "run_ci_lock3_wave17_43_gate.py"
NEW_DOCS = (MEMO, SPECS, PATCH)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("ci_lock3_gate_under_test", RUNNER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve string annotations through sys.modules
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _run(args, *, timeout=900):
    return subprocess.run(
        [sys.executable, "-B", str(RUNNER), *args],
        cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
    )


def _opt(gate, root, **over):
    base = dict(
        root=root, base=None, head="HEAD", expect_verdict=None, fast=False, include_playwright=False,
        plugin_autoload=False, pytest_args=(), pytest_timeout_s=60.0, step_timeout_s=60.0, jobs=2,
    )
    base.update(over)
    return gate.Options(**base)


# ---------------------------------------------------------------------------------------------------------
# 1. The three documents exist and are viewer-safe
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", NEW_DOCS, ids=lambda p: p.name)
def test_new_docs_exist_with_a_title_and_substance(path):
    assert path.is_file(), f"{path.name} must exist in docs/pending/"
    text = _text(path)
    assert text.startswith("# ")
    assert len(text.splitlines()) >= 80
    assert "\r" not in text, "repo policy is LF line endings"


FORBIDDEN = (
    r"\b0x[0-9a-fA-F]{40,64}\b",
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}",
    r"\bsk-[A-Za-z0-9_-]{16,}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
    r"[A-Za-z]:\\Users\\",
    r"[A-Za-z]:/Users/",
    r"/home/[a-z]",
    r"/Users/[A-Za-z]",
    r"(?i)\b(api[_-]?key|secret|password|mnemonic|seed phrase)\s*[:=]\s*\S{8,}",
)


@pytest.mark.parametrize("path", NEW_DOCS, ids=lambda p: p.name)
def test_new_docs_are_viewer_safe(path):
    text = _text(path)
    for pattern in FORBIDDEN:
        assert re.search(pattern, text) is None, f"{path.name}: leaked pattern {pattern}"


def test_docs_state_they_register_nothing_and_registry_is_unchanged():
    from apex.trials import REGISTRY_TRIALS

    assert REGISTRY_TRIALS == 320
    for path in (MEMO, SPECS):
        text = _text(path)
        assert "`docs/HL_EDGE.md`" in text and "REGISTRY_TRIALS = 320" in text
        assert re.search(r"[Nn]ot registered|registers? nothing|Nothing here is registered", text)
    assert "Trial count goes to 321" not in _text(ROOT / "docs" / "HL_EDGE.md")


# ---------------------------------------------------------------------------------------------------------
# 2. H3 / H4 memo: constants come from code, arithmetic is recomputed
# ---------------------------------------------------------------------------------------------------------
def test_memo_toxic_flow_constants_match_the_engine_and_are_quoted():
    from apex.desk import intafaced_mm_engine as mm

    assert (mm.O2_WIDEN_THRESHOLD, mm.O2_PULL_THRESHOLD, mm.O2_WIDEN_SLOPE) == (D("0.50"), D("0.80"), D("2"))
    assert (mm.H1_WIDEN_THRESHOLD, mm.H1_PULL_THRESHOLD, mm.H1_WIDEN_SLOPE) == (D("0.40"), D("0.80"), D("3"))
    assert (mm.MARKOUT_TOXIC_BP, mm.MARKOUT_SEVERE_BP, mm.MARKOUT_WIDEN_STEP_BP) == (D("-5"), D("-15"), D("5"))
    assert (mm.O4_WATCH_MULT, mm.O4_ALERT_MULT, mm.MAX_WIDEN_MULTIPLIER) == (D("1.5"), D("2.5"), D("8"))
    assert mm.REDUCE_ONLY_SKEW_BP == D("3") and mm.DEFAULT_MAKER_FEE_BP == D("1.5")
    memo = _text(MEMO)
    for needle in (
        "O2_WIDEN_THRESHOLD", "O2_PULL_THRESHOLD", "H1_WIDEN_THRESHOLD", "H1_PULL_THRESHOLD",
        "MARKOUT_TOXIC_BP", "MARKOUT_SEVERE_BP", "O4_WATCH_MULT", "O4_ALERT_MULT", "REDUCE_ONLY_SKEW_BP",
        "MAX_WIDEN_MULTIPLIER", "`p >= 0.50`", "`p >= 0.80`", "`s >= 0.40`", "`s >= 0.80`",
        "below -5 bp", "at or below -15 bp", "x8 maximum", "DEFAULT_MAKER_FEE_BP = 1.5",
    ):
        assert needle in memo, needle


def test_memo_locked_intafaced_economics_match_the_adapter_and_agents_md():
    from apex.desk.intafaced_adapter import INTAFACED_LOCKED_SPEC as spec

    assert spec["perp_builder_fee_bp"] == D("2.5") and spec["perp_builder_fee_frac"] == D("0.00025")
    assert spec["all_in_taker_bp"] == D("7.0") and spec["all_in_taker_frac"] == D("0.00070")
    assert spec["venue_taker_component_bp"] == D("4.5") and spec["spot_builder_fee_bp"] == D("10")
    assert spec["margin_warning_frac"] == D("0.80") and spec["one_click_cap_usd"] == D("10000")
    assert spec["builder_fee_accrues_to_apex"] is False
    assert spec["apex_reads_customer_orders"] is False and spec["apex_holds_customer_funds"] is False
    memo = _text(MEMO)
    for needle in ("2.5 bp", "7.0 bp", "10 bp", "0.80", "builder_fee_accrues_to_apex", "Three-plane isolation",
                   "Plane 1", "Plane 2", "Plane 3", "HARD_CAP_USD", "$250,000", "MARGIN_MAX = 0.80",
                   "500,000 HYPE", "183 days", "Hard Line"):
        assert needle in memo, needle
    agents = _text(ROOT / "AGENTS.md")
    for fact in ("`0.025%` perps (`0.070%` all-in taker)", "`0.10%` spot", "`80%` margin warning"):
        assert fact in agents, fact


def test_memo_break_even_algebra_is_internally_consistent():
    memo = _text(MEMO)
    h = D("-1.73") + D("1.90") + D("0.30")
    assert h == D("0.47")
    assert h - D("1.90") - D("3.00") == D("-4.43")  # the recorded "about -4.5" at standard builder fees
    assert "`h = 0.47 bp`" in memo and "-4.43" in memo
    for h_val, row in ((D("0.47"), "| 0.47 (implied by the measurement) | -1.03 | +0.17 | +0.47 | +0.57 | +0.77 |"),
                       (D("1.50"), "| 1.50 | 0.00 | +1.20 | +1.50 | +1.60 | +1.80 |"),
                       (D("3.00"), "| 3.00 | +1.50 | +2.70 | +3.00 | +3.10 | +3.30 |"),
                       (D("6.00"), "| 6.00 | +4.50 | +5.70 | +6.00 | +6.10 | +6.30 |")):
        cells = [h_val - f for f in (D("1.5"), D("0.3"), D("0.0"), D("-0.1"), D("-0.3"))]
        rebuilt = " | ".join("0.00" if c == 0 else f"{c:+.2f}" for c in cells)
        assert rebuilt in row, (h_val, rebuilt)
        assert row in memo
    for f, h_star in ((D("1.5"), "3.40"), (D("0.8"), "2.70"), (D("0.0"), "1.90"), (D("-0.1"), "1.80"), (D("-0.3"), "1.60")):
        assert f"{D('1.90') + f:.2f}" == h_star
    assert "| `h*` | 3.40 | 2.70 | 1.90 | 1.80 | 1.60 |" in memo


def _recall_needed(a_star, q, s=D("0.25"), m_b=D("0.5"), a0=D("1.90")):
    m_t = (a0 + (1 - s) * m_b) / s

    def a_eff(r):
        tox, ben = (1 - r) * s, (1 - q) * (1 - s)
        return (tox * m_t - ben * m_b) / (tox + ben), tox + ben

    lo, hi = D(0), D("0.999")
    for _ in range(200):
        mid = (lo + hi) / 2
        if a_eff(mid)[0] > a_star:
            lo = mid
        else:
            hi = mid
    return hi, a_eff(hi)[1]


def test_memo_filter_recall_table_is_reproduced_exactly():
    memo = _text(MEMO)
    assert f"{(D('1.90') + D('0.75') * D('0.5')) / D('0.25'):.1f}" == "9.1"  # implied toxic markout m_T
    assert "`m_T = 9.1 bp`" in memo
    for a_star in (D("0.17"), D("0.47"), D("1.00"), D("1.60")):
        cells = []
        for q in (D("0.10"), D("0.30")):
            r, keep = _recall_needed(a_star, q)
            cells += [f"{r * 100:.1f}%", f"{keep * 100:.1f}%"]
        row = f"| {a_star:.2f} |"
        line = next(ln for ln in memo.splitlines() if ln.startswith(row))
        for cell in cells:
            assert cell in line, (a_star, cell, line)


def test_memo_capital_and_daily_dollar_tables():
    # The memo's whole-dollar figures round half to even (-$86.5 prints as -$86). Format under a fresh default context: ccxt's
    # precision helpers leave the thread's context at ROUND_HALF_UP, which made this test order-dependent in one process.
    with decimal.localcontext(decimal.Context()):
        _memo_capital_and_daily_dollar_tables()


def _memo_capital_and_daily_dollar_tables():
    memo = _text(MEMO)
    cap = D("250000")
    for inventory, equity in ((D("2500"), "$50,000"), (D("5000"), "$100,000"), (D("10000"), "$200,000")):
        assert f"{inventory / D('0.05'):,.0f}" == equity.lstrip("$")
        assert equity in memo
    assert D("200000") / cap == D("0.8")
    for volume, row in ((D("500000"), ["-$86", "$0", "$15", "$30", "$50"]),
                        (D("10000000"), ["-$1,730", "$0", "$300", "$600", "$1,000"]),
                        (D("35700000"), ["-$6,176", "$0", "$1,071", "$2,142", "$3,570"])):
        got = [volume * p / D(10000) for p in (D("-1.73"), D(0), D("0.3"), D("0.6"), D("1.0"))]
        fmt = [("-$" if v < 0 else "$") + f"{abs(v):,.0f}" for v in got]
        assert fmt == row
        assert " | ".join(row) in memo


def test_memo_hip3_hurdle_and_volume_tables():
    memo = _text(MEMO)
    cap, stake, bp = D("250000"), D("500000"), D("10000")
    for price, mult in ((D(15), 30), (D(25), 50), (D(40), 80), (D(60), 120)):
        stake_usd = stake * price
        assert stake_usd / cap == mult
        hurdle = stake_usd * D("0.08") + D("250000")
        per_day = hurdle / D(365)
        assert f"${stake_usd:,.0f}" in memo and f"${hurdle:,.0f}" in memo and f"${per_day:,.0f}" in memo
        row = next(ln for ln in memo.splitlines() if ln.startswith(f"| ${price} |") and "M |" in ln)
        for b in (D("0.45"), D("2.0"), D("4.5"), D("2.5")):
            assert f"${per_day / (b / bp) / D(10) ** 6:.1f}M" in row, (price, b)
    assert "30x" in memo and "120x" in memo


# ---------------------------------------------------------------------------------------------------------
# 3. TWAP-Follow and Depeg-With-Redemption specs
# ---------------------------------------------------------------------------------------------------------
def test_specs_pinned_constants_match_the_flow_calendar_desk():
    from apex import flow_calendar_desk as fcd

    assert fcd.TWAP_DEFAULT_VISIBILITY_DELAY_MS == 5_000
    assert fcd.TWAP_DEFAULT_MIN_REMAINING_MIN == D("15") and fcd.TWAP_DEFAULT_MIN_ADV_SHARE == D("0.005")
    assert fcd.COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD == D("50000")
    assert fcd.DEPEG_DEFAULT_MAX_ENTRY_PRICE == D("0.97") and fcd.DEPEG_DEFAULT_MAX_REDEMPTION_DAYS == D("14")
    assert fcd.DEPEG_DEFAULT_MIN_BACKING_RATIO == D("1.00") and fcd.DEPEG_DEFAULT_MIN_NET_BP == D("50")
    assert fcd.HL_TAKER_FEE_BP == D("4.5") and fcd.HL_MAKER_FEE_BP == D("1.5")
    assert fcd.COUPLING6_MIN_NEG_FUNDING_HOURLY == D("-0.0002") and fcd.COUPLING6_DEFAULT_MAX_PAIR_RATIO == D("0.50")
    spec = _text(SPECS)
    for needle in (
        "`TWAP_DEFAULT_VISIBILITY_DELAY_MS = 5,000`", "`TWAP_DEFAULT_MIN_REMAINING_MIN = 15`",
        "`TWAP_DEFAULT_MIN_ADV_SHARE = 0.005`", "`COUPLING4_DEFAULT_VETO_MIN_NOTIONAL_USD = 50,000`",
        "`DEPEG_DEFAULT_MAX_ENTRY_PRICE = 0.97`", "`DEPEG_DEFAULT_MAX_REDEMPTION_DAYS = 14`",
        "`DEPEG_DEFAULT_MIN_BACKING_RATIO = 1.00`", "`DEPEG_DEFAULT_MIN_NET_BP = 50`",
        "`HL_TAKER_FEE_BP = 4.5`", "`HL_MAKER_FEE_BP = 1.5`", "`COUPLING6_MIN_NEG_FUNDING_HOURLY = -0.0002`",
        "`O2_WIDEN_THRESHOLD = 0.50`", "`O2_PULL_THRESHOLD = 0.80`", "`H1_WIDEN_THRESHOLD = 0.40`",
        "`O4_WATCH_MULT = 1.5`", "`O4_ALERT_MULT = 2.5`", "`REGISTRY_TRIALS = 320`",
    ):
        assert needle in spec, needle


def test_specs_pre_registered_pass_bar_and_causality_language():
    spec = _text(SPECS)
    for needle in (
        "`>= 0.75`", "`DSR >= 0.95`", "`PBO < 0.25`", "`>= 30`", "**2x costs**", "**one bar", "prefix_sha256",
        "`C04`", "`H10`", "`H11`", "`C06`", "I2", "Hard Line 1",
        "4.5 bp per side", "1.5 bp per side", "`O4`", "`H1`", "`O2`",
    ):
        assert needle in spec, needle
    assert "V_red - P_mkt - gas - swap_fee - redemption_fee - time_value_cost - counterparty_haircut" in spec
    for hole in ("G1", "G2", "G3", "G4", "G5"):
        assert f"**{hole}**" in spec


def test_specs_dsr_benchmark_and_sample_size_table_are_recomputed():
    pytest.importorskip("scipy")
    from scipy import stats

    from apex.backtest.metrics import expected_max_sharpe
    from apex.hl_edge import FIRM_VAR_SR
    from apex.trials import REGISTRY_TRIALS

    sr0 = expected_max_sharpe(REGISTRY_TRIALS + 1, FIRM_VAR_SR)
    assert f"{sr0:.4f}" == "0.1389" and f"{sr0 * math.sqrt(365):.2f}" == "2.65"
    z = stats.norm.ppf(0.95)
    cells = []
    for n in (30, 60, 90, 180, 365):
        sr = sr0 + z / math.sqrt(n - 1)
        for _ in range(60):
            sr = sr0 + z * math.sqrt(1 + 0.5 * sr * sr) / math.sqrt(n - 1)
        cells.append(f"{sr * math.sqrt(365):.1f}")
    assert cells == ["8.8", "6.9", "6.1", "5.0", "4.3"]
    spec = _text(SPECS)
    assert "| Minimum annualised Sharpe for `DSR >= 0.95` | " + " | ".join(cells) + " |" in spec
    assert "0.1389" in spec and "2.65 annualised" in spec


def test_twap_follow_scorer_behaves_as_the_spec_describes():
    from apex import flow_calendar_desk as fcd

    now = 1_795_996_800_000
    minute = 60_000

    def order(**over):
        kw = dict(
            twap_id="tw-1", coin="BTC", side="BUY", status="ACTIVE", verified_onchain=True,
            recv_ms=now - 10 * minute, start_ms=now - 10 * minute, end_ms=now + 60 * minute,
            total_notional_usd=D("2000000"), remaining_notional_usd=D("1700000"),
            adv_24h_usd=D("100000000"), orderbook_depth_usd=D("500000"), hl_funding_rate_hourly=D("0.0000125"),
        )
        kw.update(over)
        return fcd.TwapOrder(**kw)

    ok = fcd.evaluate_twap_follow(order(), now_ms=now, desired_notional_usd=D("5000"))
    assert ok.action == "FOLLOW_TWAP_LONG" and ok.direction == 1 and ok.hold_until_ms == now + 60 * minute
    assert ok.approved_notional_usd == D("5000") and not ok.reject_reasons

    sell = fcd.evaluate_twap_follow(order(side="SELL"), now_ms=now, desired_notional_usd=D("5000"))
    assert sell.action == "FOLLOW_TWAP_SHORT" and sell.direction == -1

    early = fcd.evaluate_twap_follow(order(recv_ms=now - 1_000), now_ms=now, desired_notional_usd=D("5000"))
    assert early.action == "SKIP" and "TWAP_NOT_YET_CAUSALLY_VISIBLE" in early.reject_reasons

    short = fcd.evaluate_twap_follow(order(end_ms=now + 10 * minute), now_ms=now, desired_notional_usd=D("5000"))
    assert "TWAP_REMAINING_DURATION_TOO_SHORT" in short.reject_reasons

    tiny = fcd.evaluate_twap_follow(order(remaining_notional_usd=D("100000")), now_ms=now, desired_notional_usd=D("5000"))
    assert "TWAP_REMAINING_SIZE_BELOW_ADV_THRESHOLD" in tiny.reject_reasons

    thin = fcd.evaluate_twap_follow(order(orderbook_depth_usd=D("10000")), now_ms=now, desired_notional_usd=D("5000"))
    assert "INSUFFICIENT_ORDERBOOK_DEPTH" in thin.reject_reasons

    unverified = fcd.evaluate_twap_follow(order(verified_onchain=False), now_ms=now, desired_notional_usd=D("5000"))
    assert "TWAP_NOT_VERIFIED_ONCHAIN" in unverified.reject_reasons and unverified.action == "SKIP"


def test_depeg_scorer_refuses_unbacked_paused_and_unverified_and_accepts_the_solvent_case():
    from apex import flow_calendar_desk as fcd

    now = 1_795_996_800_000
    addr = "0x" + "ab" * 20

    def score(**over):
        kw = dict(
            asset="USDX", asset_kind="STABLECOIN", now_ms=now, telemetry_timestamp_ms=now - 1_000,
            market_price=D("0.95"), redemption_rail_verified=True, redemption_contract_address=addr,
        )
        kw.update(over)
        return fcd.evaluate_depeg_redemption(**kw)

    good = score()
    assert good.action == "BUY_DEPEG_AND_REDEEM" and good.net_redemption_bp > D("50") and not good.reject_reasons

    knife = score(backing_ratio=D("0.90"), market_price=D("0.60"))
    assert knife.action == "REJECT_INSOLVENT_OR_UNVERIFIED"
    assert "INSOLVENT_UNDERCOLLATERALIZED_BACKING" in knife.reject_reasons and knife.approved_spot_notional_usd == 0

    for over, code in (
        (dict(redemption_rail_verified=False), "NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL"),
        (dict(redemption_contract_address="0x" + "0" * 40), "INVALID_REDEMPTION_CONTRACT_ADDRESS"),
        (dict(redemption_paused=True), "REDEMPTION_RAIL_PAUSED"),
        (dict(redemption_days=D("15")), "REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS"),
    ):
        res = score(**over)
        assert res.action == "REJECT_INSOLVENT_OR_UNVERIFIED" and code in res.reject_reasons, code

    shallow = score(market_price=D("0.985"))
    assert shallow.action == "SKIP" and "PRICE_NOT_BELOW_DEPEG_THRESHOLD" in shallow.reject_reasons

    # Coupling #6 never overrides a failed solvency gate.
    paired = score(perp_venue_available=True, perp_funding_rate_hourly=D("-0.0005"))
    assert paired.action == "BUY_DEPEG_AND_REDEEM_WITH_CARRY" and paired.coupling6_distress_carry["enabled"] is True
    blocked = score(backing_ratio=D("0.90"), perp_venue_available=True, perp_funding_rate_hourly=D("-0.0005"))
    assert blocked.coupling6_distress_carry["enabled"] is False

    with pytest.raises(ValueError):
        score(telemetry_timestamp_ms=now - 10 * 60_000)  # stale telemetry fails closed

    spec = _text(SPECS)
    for code in ("NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL", "INVALID_REDEMPTION_CONTRACT_ADDRESS", "REDEMPTION_RAIL_PAUSED",
                 "INSOLVENT_UNDERCOLLATERALIZED_BACKING", "REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS",
                 "REJECT_INSOLVENT_OR_UNVERIFIED"):
        assert code in spec, code


# ---------------------------------------------------------------------------------------------------------
# 4. The gate runner: listing, static mode, pure helpers, read-only behaviour
# ---------------------------------------------------------------------------------------------------------
def test_runner_source_is_read_only_and_never_imports_live_code():
    src = _text(RUNNER)
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("apex.live") for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("apex")
    assert "shell=True" not in src and "os.system" not in src
    assert "PAPER_SHADOW_ONLY = True" in src and "LIVE_ORDER_CAPABLE = False" in src
    assert "\r" not in src


def test_list_suites_json_lists_only_existing_test_files():
    proc = _run(["--list-suites", "--json"])
    assert proc.returncode == 0, proc.stderr
    doc = json.loads(proc.stdout)
    assert doc["schema"] == "apex.ci_lock3_gate.v1" and doc["missing"] == []
    paths = [row["path"] for row in doc["suites"]]
    assert doc["count"] == len(paths) == len(set(paths)) and doc["count"] >= 90
    for row in doc["suites"]:
        assert row["exists"] is True and (ROOT / row["path"]).is_file(), row
        assert row["path"].startswith("tests/test_") and row["path"].endswith(".py")
        assert row["tier"] in ("anchor", "engine", "wave17_34", "wave35_43")
    for anchor in ("tests/test_live_reachability.py", "tests/test_lane_guard.py", "tests/test_trial_count_lockstep.py",
                   "tests/test_server_viewer_hardening.py", "tests/test_alpha_genesis_meta_engine.py",
                   "tests/test_wave43b_strategy_specs_and_ci_lock3_runner.py"):
        assert anchor in paths, anchor
    assert 0 < doc["fast_count"] < doc["count"]
    assert "tests/test_wave41f_v22_1_end_to_end_capstone.py" in doc["playwright_files"]
    assert "C:\\Users" not in proc.stdout and str(ROOT) not in proc.stdout


def test_list_suites_text_mode_and_missing_pinned_suites_exit_nonzero(gate, tmp_path, capsys):
    assert gate.main(["--list-suites"]) == 0
    assert "suites" in capsys.readouterr().out
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_wave40a_toy.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    code = gate.main(["--root", str(tmp_path), "--list-suites", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "tests/test_live_reachability.py" in out["missing"] and "tests/test_alpha_genesis*.py" in out["missing"]
    assert [row["path"] for row in out["suites"]] == ["tests/test_wave40a_toy.py"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for the JS and MJS syntax steps")
def test_quick_static_json_runs_clean_with_exit_zero():
    # worktree_unchanged is skipped here only because other tests may write temp files in parallel (xdist);
    # it has its own deterministic unit test below.
    proc = _run(["--quick-static", "--skip", "worktree_unchanged", "--json"], timeout=1200)
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-1500:]
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["paper_shadow_only"] is True and report["live_order_capable"] is False
    steps = {s["id"]: s for s in report["steps"]}
    assert set(steps) == {"compile", "js_syntax", "mjs_syntax", "security_audit", "lane_guard"}
    for sid in ("compile", "js_syntax", "mjs_syntax", "security_audit"):
        assert steps[sid]["status"] == "PASS", steps[sid]
    assert steps["lane_guard"]["status"] == "SKIPPED"
    assert steps["js_syntax"]["detail"]["checked"] >= 18
    assert steps["mjs_syntax"]["detail"]["pinned_missing"] == [] and steps["mjs_syntax"]["detail"]["checked"] >= 80
    assert steps["security_audit"]["detail"]["passed"] == 7 and steps["security_audit"]["detail"]["violations"] == 0
    assert "C:\\Users" not in proc.stdout and str(ROOT) not in proc.stdout


def test_parse_helpers(gate):
    audit = "\n".join(
        ["APEX Static Security Audit: PASS (root=somewhere)"]
        + [f"  [PASS] check_{i}: scanned={i + 1} violations=0" for i in range(7)]
    )
    assert gate.parse_audit(audit) == {"checks": 7, "passed": 7, "violations": 0, "failed_checks": []}
    bad = audit.replace("[PASS] check_3: scanned=4 violations=0", "[FAIL] check_3: scanned=4 violations=2")
    parsed = gate.parse_audit(bad)
    assert parsed["passed"] == 6 and parsed["violations"] == 2 and parsed["failed_checks"] == ["check_3"]

    assert gate.parse_pytest_summary("2076 passed, 3 skipped, 41 deselected, 2 warnings in 120.3s (0:02:00)") == {
        "passed": 2076, "skipped": 3, "deselected": 41, "warnings": 2,
    }
    assert gate.parse_pytest_summary("1 failed, 5 passed, 1 error in 1.0s")["errors"] == 1
    assert gate.parse_pytest_summary("no summary here") == {}


def test_soak_evaluation_pins_468_37_28(gate):
    good = {
        "verdict": "PASS", "summary": {"tests_total": 468, "tests_pass": 468, "tests_fail": 0},
        "nextgen_hotpath": {"ok": True, "checks_total": 37, "checks_pass": 37},
        "runner_hotpath_wiring": {"ok": True, "checks_total": 28, "checks_pass": 28},
    }
    ok, detail = gate.evaluate_soak(good)
    assert ok and detail["node_tests"] == "468/468" and detail["nextgen_hotpath_checks"] == "37/37"
    assert detail["runner_wiring_checks"] == "28/28"
    grown = json.loads(json.dumps(good))
    grown["summary"].update(tests_total=500, tests_pass=500)
    assert gate.evaluate_soak(grown)[0] is True  # minimums, not exact counts, so new tests never break the gate
    # An optional bot cross-check that `node --test` skips (ethers not installed, symlinks need privileges) is not a failure,
    # but only in the bots that carry one; a skip elsewhere, a cancelled test or a todo still fails the soak.
    skipped = json.loads(json.dumps(good))
    skipped["summary"].update(tests_total=470)
    skipped["bots"] = [{"id": "keepers_evm", "tests": {"skipped": 2, "cancelled": 0, "todo": 0}}]
    ok, detail = gate.evaluate_soak(skipped)
    assert ok and detail["node_tests_skipped"] == 2
    for bot in ({"id": "meme_jito_bot", "tests": {"skipped": 2}}, {"id": "keepers_evm", "tests": {"skipped": 2, "cancelled": 1}},
                {"id": "keepers_evm", "tests": {"skipped": 2, "todo": 1}}, {"id": "keepers_evm", "tests": {"skipped": 1}}):
        broken = json.loads(json.dumps(skipped))
        broken["bots"] = [bot]
        assert gate.evaluate_soak(broken)[0] is False, bot
    for mutate in (
        lambda d: d["summary"].update(tests_pass=467, tests_fail=1),
        lambda d: d["summary"].update(tests_total=467, tests_pass=467),
        lambda d: d["nextgen_hotpath"].update(checks_pass=36),
        lambda d: d["runner_hotpath_wiring"].update(checks_total=27, checks_pass=27),
        lambda d: d.update(verdict="FAIL"),
        lambda d: d["nextgen_hotpath"].update(ok=False),
    ):
        broken = json.loads(json.dumps(good))
        mutate(broken)
        assert gate.evaluate_soak(broken)[0] is False


def test_scrub_removes_checkout_and_user_paths(gate):
    text = f"{ROOT}\\apex\\x.py and {ROOT.as_posix()}/apex and C:\\Users\\Someone\\file and /home/runner/work"
    out = gate.scrub(text, ROOT)
    assert str(ROOT) not in out and ROOT.as_posix() not in out
    assert "Someone" not in out and "runner" not in out and "<repo>" in out and "<home>" in out


def test_child_environment_is_disarmed_and_safe(gate, monkeypatch):
    monkeypatch.setenv("PYTHONMALLOC", "malloc")
    monkeypatch.setenv("APEX_DEPLOY_ARMED", "1")
    monkeypatch.setenv("APEX_MEV_LIVE_ARMED", "1")
    env = gate.child_env(plugin_autoload=False)
    assert "PYTHONMALLOC" not in env
    assert env["APEX_DEPLOY_ARMED"] == "0" and env["APEX_MEV_LIVE_ARMED"] == "0"
    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1" and env["PYTHONDONTWRITEBYTECODE"] == "1"
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in gate.child_env(plugin_autoload=True)  # CI turns xdist back on


def test_step_selection_and_pytest_command_shape(gate):
    quick = gate.select_steps(quick_static=True, only=[], skip=[])
    assert "pytest_pack" not in quick and "node_soak" not in quick and "compile" in quick and "lane_guard" in quick
    assert gate.select_steps(quick_static=False, only=[], skip=[]) == list(gate.ALL_STEPS)
    assert gate.select_steps(quick_static=False, only=["node_soak", "mjs_syntax"], skip=[]) == ["mjs_syntax", "node_soak"]
    assert "compile" not in gate.select_steps(quick_static=False, only=[], skip=["compile"])

    opt = _opt(gate, ROOT, pytest_args=("-n", "auto"))
    argv = gate.build_pytest_argv(opt, ["tests/test_a.py", "tests/test_b.py"])
    assert argv[1:5] == ["-B", "-u", "-m", "pytest"] and "no:cacheprovider" in argv
    assert argv[argv.index("-k") + 1] == "not playwright" and argv[-2:] == ["tests/test_a.py", "tests/test_b.py"]
    assert "-n" in argv
    with_pw = gate.build_pytest_argv(_opt(gate, ROOT, include_playwright=True), ["tests/test_a.py"])
    assert "-k" not in with_pw

    for bad in (["--only", "bogus"], ["--skip", "nope"], ["--quick-static", "--fast"]):
        assert gate.main(bad) == 2


def test_resolve_suites_marks_playwright_files_and_pins_tiers(gate):
    suites, missing = gate.resolve_suites(ROOT)
    assert missing == []
    by_path = {s.path: s for s in suites}
    assert by_path["tests/test_wave41f_v22_1_end_to_end_capstone.py"].playwright_tests is True
    assert by_path["tests/test_wave41f_v22_1_end_to_end_capstone.py"].tier == "wave35_43"
    assert by_path["tests/test_wave30d_v21_12_neural_mesh_terminal.py"].tier == "wave17_34"
    assert by_path["tests/test_live_reachability.py"].tier == "anchor"
    assert by_path["tests/test_mm_quoting_engine.py"].tier == "engine"
    assert by_path["tests/test_trial_count_lockstep.py"].playwright_tests is False
    fast = {s.path for s in gate.select_suites(suites, gate.FAST_TIERS)}
    assert "tests/test_wave30d_v21_12_neural_mesh_terminal.py" not in fast
    assert "tests/test_wave42c_bot_runners_hotpath_integration.py" in fast


CRASH_DUMP = (
    "Windows fatal exception: access violation\n\n"
    "Current thread 0x00001234 (most recent call first):\n"
    '  File "<repo>\\apex\\alpha_combiner_engine.py", line 1260 in compute_causal_ic\n'
    '  File "<repo>\\tests\\test_wave30c_orthogonal_alpha_exec_mesh.py", line 477 in test_prefix_sha256_causality\n'
    '  File "<home>\\site-packages\\_pytest\\python.py", line 166 in pytest_pyfunc_call\n'
)


def test_native_crash_classification_and_batching_helpers(gate):
    for code in (0, 1, 2, 3, 4, 5):
        assert gate.is_native_crash(code, False) is False
    assert gate.is_native_crash(3221225477, False) is True  # 0xC0000005 access violation
    assert gate.is_native_crash(-11, False) is True          # SIGSEGV on POSIX
    assert gate.is_native_crash(124, True) is False          # a timeout is not a crash
    assert gate.is_native_crash(127, False) is False         # the executable could not be started
    items = [f"tests/test_{i}.py" for i in range(23)]
    assert [len(b) for b in gate.chunk(items, 10)] == [10, 10, 3]
    assert gate.chunk(items, 0) == [items] and gate.chunk(items, 50) == [items]
    assert sum(gate.chunk(items, 7), []) == items
    site = gate.find_crash_site(CRASH_DUMP)
    assert site == {"file": "tests/test_wave30c_orthogonal_alpha_exec_mesh.py", "line": 477,
                    "test": "test_prefix_sha256_causality"}
    assert gate.find_crash_site("no frames here") is None


def _scripted_run_cmd(script, calls):
    """Return a run_cmd stand-in that replays (returncode, stdout) pairs in order and records every call."""
    queue = list(script)

    def fake(argv, **kwargs):
        calls.append(list(argv))
        code, out = queue.pop(0) if queue else (0, "1 passed in 0.1s")
        return code, out, "", False

    return fake


def test_pytest_step_batches_the_pack_and_sums_counts(gate, monkeypatch):
    calls = []
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd([], calls))
    result = gate.step_pytest(_opt(gate, ROOT, batch_size=10))
    n_suites = len(gate.select_suites(gate.resolve_suites(ROOT)[0], gate.ALL_TIERS))
    assert result.status == "PASS" and result.detail["batches"] == -(-n_suites // 10) == len(calls)
    assert result.detail["counts"]["passed"] == len(calls) and result.detail["native_crash_retries"] == 0
    assert "crash_events" not in result.detail
    one = []
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd([], one))
    single = gate.step_pytest(_opt(gate, ROOT, batch_size=0))
    assert single.detail["batches"] == 1 and len(one) == 1  # CI mode: one process for the whole pack


def test_pytest_step_retries_a_native_crash_once_and_reports_it(gate, monkeypatch):
    calls = []
    script = [(3221225477, CRASH_DUMP), (0, "10 passed in 1.0s")]
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd(script, calls))
    result = gate.step_pytest(_opt(gate, ROOT, batch_size=0))
    assert result.status == "PASS" and len(calls) == 2
    assert result.detail["native_crash_retries"] == 1
    event = result.detail["crash_events"][0]
    assert event["action"] == "RETRY" and event["returncode"] == 3221225477
    assert event["site"]["test"] == "test_prefix_sha256_causality"


def test_pytest_step_fails_when_a_crash_repeats_and_never_retries_real_failures(gate, monkeypatch):
    calls = []
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd([(3221225477, CRASH_DUMP)] * 2, calls))
    crashed = gate.step_pytest(_opt(gate, ROOT, batch_size=0, crash_retries=1))
    assert crashed.status == "FAIL" and len(calls) == 2
    assert [e["action"] for e in crashed.detail["crash_events"]] == ["RETRY", "FAIL"]

    calls.clear()
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd([(1, "1 failed, 9 passed in 1.0s")], calls))
    failed = gate.step_pytest(_opt(gate, ROOT, batch_size=0, crash_retries=3))
    assert failed.status == "FAIL" and len(calls) == 1  # a real test failure is final, not a flake to retry
    assert failed.detail["counts"] == {"failed": 1, "passed": 9} and failed.detail["native_crash_retries"] == 0

    calls.clear()
    monkeypatch.setattr(gate, "run_cmd", _scripted_run_cmd([(3221225477, CRASH_DUMP)], calls))
    no_retry = gate.step_pytest(_opt(gate, ROOT, batch_size=0, crash_retries=0))
    assert no_retry.status == "FAIL" and len(calls) == 1


def test_batch_and_retry_flags_are_exposed_on_the_command_line(gate):
    args = gate.build_parser().parse_args(["--batch-size", "0", "--crash-retries", "2"])
    assert (args.batch_size, args.crash_retries) == (0, 2)
    defaults = gate.build_parser().parse_args([])
    assert (defaults.batch_size, defaults.crash_retries) == (10, 1)


def test_worktree_unchanged_step_detects_mutation(gate, tmp_path, monkeypatch):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required")
    subprocess.run([git, "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run([git, "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run([git, "-C", str(tmp_path), "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", "x"],
                   check=True)
    clean = gate.run_gate(_opt(gate, tmp_path), [gate.STEP_CLEAN])
    assert clean["ok"] is True and clean["steps"][0]["status"] == "PASS"

    def mutator(opt):
        (opt.root / "stray.txt").write_text("written by a step\n", encoding="utf-8")
        return gate.StepResult("mutator", "writes a file", gate.PASS)

    monkeypatch.setitem(gate.STEP_FUNCS, "mutator", mutator)
    dirty = gate.run_gate(_opt(gate, tmp_path), ["mutator", gate.STEP_CLEAN])
    assert dirty["ok"] is False
    last = dirty["steps"][-1]
    assert last["id"] == "worktree_unchanged" and last["status"] == "FAIL" and "?? stray.txt" in last["detail"]["added"]


def test_lane_guard_step_reports_skip_without_base_and_checks_verdict(gate, monkeypatch):
    skipped = gate.step_lane(_opt(gate, ROOT))
    assert skipped.status == "SKIPPED"

    def fake_run(argv, **kw):
        return 0, json.dumps({"ok": True, "verdict": "PASS_LANE_B", "lane_b_files": ["x"], "reason": "r"}), "", False

    monkeypatch.setattr(gate, "run_cmd", fake_run)
    wrong = gate.step_lane(_opt(gate, ROOT, base="main", expect_verdict="PASS_LANE_A"))
    assert wrong.status == "FAIL" and wrong.detail["verdict"] == "PASS_LANE_B"
    right = gate.step_lane(_opt(gate, ROOT, base="main", expect_verdict="PASS_LANE_B"))
    assert right.status == "PASS"


# ---------------------------------------------------------------------------------------------------------
# 5. The CI Lock #3 workflow patch
# ---------------------------------------------------------------------------------------------------------
def _diff_blocks(text):
    return re.findall(r"```diff\n(.*?)```", text, re.DOTALL)


def _git_apply(tmp_path, rel_target, patch_text, *, fresh_copy=True):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required")
    target = tmp_path / rel_target
    target.parent.mkdir(parents=True, exist_ok=True)
    if fresh_copy:
        shutil.copyfile(ROOT / rel_target, target)
    patch = tmp_path / "p.patch"
    patch.write_text(patch_text, encoding="utf-8", newline="\n")
    forward = subprocess.run([git, "apply", "--check", str(patch)], cwd=str(tmp_path), capture_output=True, text=True)
    if forward.returncode == 0:
        subprocess.run([git, "apply", str(patch)], cwd=str(tmp_path), check=True)
        return "applied"
    reverse = subprocess.run([git, "apply", "--check", "--reverse", str(patch)], cwd=str(tmp_path),
                             capture_output=True, text=True)
    assert reverse.returncode == 0, "patch neither applies nor is already applied:\n" + forward.stderr
    return "already_applied"


def test_ci_patch_doc_has_three_exact_diffs_touching_only_the_expected_files():
    doc = _text(PATCH)
    blocks = _diff_blocks(doc)
    assert len(blocks) == 3  # new steps, companion pin test, optional timeout bump
    touched = [re.findall(r"^diff --git a/(\S+) b/", b, re.MULTILINE) for b in blocks]
    assert touched == [[".github/workflows/tests.yml"], ["tests/test_fast_gate_coverage.py"], [".github/workflows/tests.yml"]]
    for needle in ("gh auth refresh -s workflow", "Fast Gate (Security, JS, Live & UI)", "lane-b", "workflow",
                   "scripts/run_ci_lock3_wave17_43_gate.py", "--only pytest_pack", "--only mjs_syntax,node_soak",
                   "468/468 + 37/37 + 28/28", "not applied", "Rollback", "Open Owner Decision"):
        assert needle.lower() in doc.lower(), needle
    assert "__TIMING__" not in doc


def test_ci_patch_applies_to_current_workflow_and_keeps_required_check_name(tmp_path):
    yaml = pytest.importorskip("yaml")
    blocks = _diff_blocks(_text(PATCH))
    _git_apply(tmp_path, ".github/workflows/tests.yml", blocks[0])
    _git_apply(tmp_path, ".github/workflows/tests.yml", blocks[2], fresh_copy=False)  # independent hunk, applies on top
    data = yaml.safe_load((tmp_path / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8"))
    job = data["jobs"]["fast-gate"]
    assert job["name"] == "Fast Gate (Security, JS, Live & UI)"
    assert list(data["jobs"]) == ["fast-gate", "full-suite"]
    names = [s.get("name") for s in job["steps"]]
    assert "CI Lock #3 - Wave 17-43 core regression pack" in names
    assert "CI Lock #3 - Node bot hot-path syntax and soak (468/468 + 37/37 + 28/28)" in names
    assert "CI Lock" not in names  # an unquoted " #3" would truncate the name at the YAML comment marker
    assert [n for n in names if n and n.startswith("CI Lock")] == [
        "CI Lock #3 - Wave 17-43 core regression pack",
        "CI Lock #3 - Node bot hot-path syntax and soak (468/468 + 37/37 + 28/28)",
    ]
    run_blob = "\n".join(s.get("run", "") for s in job["steps"])
    assert "--only pytest_pack --plugin-autoload --batch-size 0" in run_blob
    assert "--only mjs_syntax,node_soak" in run_blob
    assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] >= 25


def test_ci_patch_companion_pin_test_applies(tmp_path):
    block = _diff_blocks(_text(PATCH))[1]
    _git_apply(tmp_path, "tests/test_fast_gate_coverage.py", block)
    text = (tmp_path / "tests" / "test_fast_gate_coverage.py").read_text(encoding="utf-8")
    assert "def test_fast_gate_runs_the_ci_lock3_runner" in text
    ast.parse(text)


# ---------------------------------------------------------------------------------------------------------
# 6. Alpha-Genesis report regenerated after the new docs, and protected files untouched
# ---------------------------------------------------------------------------------------------------------
def test_alpha_genesis_inventory_includes_the_new_docs_and_report_count_matches():
    from apex import alpha_genesis_meta_engine as ag

    inv = ag.scan_apex_strategy_universe(repo_root=ROOT)
    sources = {r.source_path for r in inv.records}
    for path in NEW_DOCS:
        assert f"docs/pending/{path.name}" in sources, path.name
    # Wave 62: the report's pending-doc count and inventory hash change with every new docs/pending/*.md, so the
    # count is checked on the generator's own render of the current disk, not on a literal frozen in the committed
    # copy. Regenerate the committed copy with:
    #   python -m apex.alpha_genesis_meta_engine --root . --top-k 40 --markdown-out docs/pending/alpha_genesis_wave31_discoveries.md
    pending_on_disk = sum(1 for p in DOCS.glob("*.md") if p.is_file() and p.name != REPORT.name)
    assert inv.pending_doc_count == pending_on_disk
    rendered = ag.render_discoveries_markdown(ag.build_alpha_genesis_snapshot(repo_root=ROOT, top_k=40))
    row = re.search(r"\| `docs/pending/\*\.md` \| (\d+) \|", rendered)
    assert row is not None and int(row.group(1)) == inv.pending_doc_count
    assert inv.inventory_sha256[:16] in rendered
    committed = _text(REPORT)
    assert re.search(r"\| `docs/pending/\*\.md` \| (\d+) \|", committed) is not None
    assert "inventory_sha256" in committed


def test_protected_and_lane_b_paths_have_no_uncommitted_edits():
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required")
    out = subprocess.run(
        [git, "status", "--porcelain", "--", "docs/HL_EDGE.md", "apex/trials.py", ".github", "apex/live", "apex/app/server.py",
         "tests/test_evidence_laneD.py", "state/mainnet/ARMED"],
        cwd=str(ROOT), capture_output=True, text=True, check=True,
    ).stdout
    assert out.strip() == "", out
