"""Wave 47 (Pure Lane A): the owner's Max-Profit Turn-On Ladder on the Strategy page.

The owner's rule (2026-12-01): every max-profit engine grouped in the one order it is switched on, zero collateral first (gas only), then
each capital stage only once the stages before it make realized profit. These tests pin:
  1. the pure builder: the stage order, where every bot, family, max-profit strategy and capital step lands, exclusions counted (never
     hidden), every row saying what is unfinished and the next step, the Sharpe-above-3 caution, exact Decimal strings and no floats;
  2. fail closed: no manifest, a tampered or unparseable manifest, a tampered cherry-pick (its evidence is dropped, the ladder stays up);
  3. the real repo: a manifest built by the orchestrator from this checkout verifies and yields the ladder with all 11 bots;
  4. invariants: paper/shadow only, no apex.live import, no writes, placed only inside the owner-only cockpit hub;
  5. the UI: first on the Alpha engines tab, every field escaped, nothing for a viewer; headless Chromium behind the production CSP at
     1440x900 and 390x844 with 0 px horizontal overflow and 0 console errors.
"""
from __future__ import annotations

import ast
import copy
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from apex import max_profit_turn_on_ladder as L
from apex import tomorrow_launch_orchestrator as T
from apex.app import apex2_data as A2
from apex.app import server as S
from apex.app import version as V

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apex" / "max_profit_turn_on_ladder.py"
APP_JS = ROOT / "apex" / "app" / "static" / "v2" / "app.js"
NOW_MS = int(datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
XSS = '<img src=x onerror="window.__pwned=1">'


def _bot(bot_id: str, phase: str, path: str, **kw: Any) -> dict:
    return {"bot_id": bot_id, "label": kw.get("label", bot_id), "rollout_phase": phase, "chain": kw.get("chain", "hyperevm (999)"),
            "gas": {"native_symbol": kw.get("sym", "HYPE"), "operator_floor_native": "0.15"}, "live_path_in_this_build": path,
            "telemetry_state": kw.get("tel", {}), "default_armed_all_zero": True, "serves_families": kw.get("fam", [])}


def _fam(fid: str, tier: str, venue: str, verdict: str, **kw: Any) -> dict:
    return {"family_id": fid, "launch_tier": tier, "venue": venue, "promotion_verdict": verdict, "day1_risk_cap_usd": kw.get("cap", "0.00"),
            "collateral_model": kw.get("coll", "HL_UNIFIED_MARGIN"), "rail_live_armable_in_this_build": kw.get("armable", False),
            "owner_armable_after_soak": kw.get("soak", False), "live_execution_rail": kw.get("rail", "apex/live/hl_core_exec.py"),
            "live_paper_metrics": {"net_pnl_usd": kw.get("pnl", "0.00"), "closed_count": "0"}, "promotion_reason": kw.get("reason"),
            "pinned_incubating_reason": kw.get("pinned"), "required_owner_unblocks": kw.get("unblocks", [])}


REFUSES = "REFUSES_ARMING_DRY_RUN_ONLY_LANE_B_PROMOTION_REQUIRED"
MANIFEST = {
    "schema": "apex.tomorrow_launch_manifest.v1", "snapshot_sha256": "a" * 64,
    "zero_collateral_launch_fleet": {"bots": [
        _bot("mev_bot", "DAY_1_IMMEDIATE", "SEALED_KIT_OWNER_ARMABLE_AFTER_SOAK", fam=["HYPEREVM_ATOMIC_FLASH_ARB"], tel={"onchain_mev": "FRESH"}),
        _bot("pga_gas_optimizer", "DAY_1_IMMEDIATE", "ADVISORY_READ_ONLY_NEVER_SIGNS", sym="NONE"),
        _bot("sol_jito_bot", "WEEK_1_SOLANA", REFUSES, chain="solana", sym="SOL", tel={"sol_jito_bot": "OFFLINE_FIXTURE_OR_NOT_RUN"}),
        _bot("sui_mev_bot", "WEEK_2_EXPANSION", REFUSES, chain="sui", sym="SUI"),
        _bot("stablecoin_depeg_bot", "PASSIVE_WATCHDOG", REFUSES, chain="multi", sym="MULTI"),
    ]},
    "twenty_family_launch_book": {
        "promotion_gate": {"launch_ready_requires": "fresh LIVE_BOOK evidence, net P&L > 0, bandit >= 1.00x"},
        "families": [
            _fam("HYPEREVM_ATOMIC_FLASH_ARB", "ZERO_COLLATERAL_ATOMIC", "hyperevm", "LAUNCH_READY_ZERO_COLLATERAL", cap="100.00", soak=True,
                 coll="ZERO_COLLATERAL_FLASHLOAN", pnl="5.52"),
            _fam("SOLANA_DEX_ATOMIC_ARB", "ZERO_COLLATERAL_ATOMIC", "solana_dex", "LAUNCH_READY_ZERO_COLLATERAL", cap="50.00",
                 rail="sol_jito_bot/", pnl="662.76"),
            _fam("CROSS_VENUE_FUNDING_ARB", "CROSS_VENUE_DELTA_NEUTRAL", "hyperliquid + binance", "LAUNCH_READY_ON_ACCOUNT", cap="5000.00",
                 rail="apex/carry_exec/", pnl="51018.55", unblocks=["Lane B PR promoting apex/carry_exec to production"]),
            _fam("OI_CROWDING_SQUEEZE", "HL_NATIVE_ALPHA", "hyperliquid", "LAUNCH_READY_ON_ACCOUNT", cap="1050.00", pnl="166.75"),
            _fam("MACRO_GOLD_TREND", "HL_NATIVE_ALPHA", "hyperliquid", "INCUBATING_SHADOW_ONLY", reason="IDLE_NO_LIVE_ACTIVITY"),
            _fam("FACTOR_RV_DISPERSION", "HL_NATIVE_ALPHA", "hyperliquid", "INCUBATING_SHADOW_ONLY", reason="UNREALIZED_ONLY_THIN_EVIDENCE", pnl="111.28"),
            _fam("LIQUIDATION_REBOUND", "HL_NATIVE_ALPHA", "hyperliquid", "AUTO_BLOCKED_BLEEDER"),
            _fam("POLYMARKET_EVENT_ALPHA", "PREDICTION_INCUBATING", "polymarket", "INCUBATING_SHADOW_ONLY", pinned="No registered trial"),
        ]},
    "core_funded_mainnet_track": {"mainnet_armed_file_present": False, "capital_ladder": [
        {"step": "PILOT", "cap_usd": "30000.00", "earn_it_with": "every gate in the runbook + owner types ARM MAINNET $30,000"},
        {"step": "TIER_2", "cap_usd": "60000.00", "earn_it_with": "7 clean days"},
        {"step": "TIER_3", "cap_usd": "100000.00", "earn_it_with": "14 more clean days"}]},
    "summary": {"all_live_paths_currently_disarmed": True},
}
CHERRY = {"snapshot_sha256": "b" * 64, "individual_strategies": [
    {"rank": "1", "strategy_id": "SPOT_PERP_BASIS_CARRY_DN", "name": "Delta-Neutral Spot-Perp Basis", "vertical": "BASIS_VRP",
     "verdict": "STRONG_OOS_PASS", "oos_sharpe": "9.8765", "cagr_pct": "7.32", "currently_selected_latest_fold": True},
    {"rank": "2", "strategy_id": "XYZ_WEEKEND_GAP_FADE_FILTERED", "name": "xyz Weekend Gap Fade", "vertical": "TRADFI_XYZ_GOLD",
     "verdict": "POSITIVE_OOS_CANDIDATE", "oos_sharpe": "2.6134", "currently_selected_latest_fold": True},
    {"rank": "3", "strategy_id": "BVOL_VRP_SHORT_STRADDLE_HEDGED", "name": "BVOL VRP", "vertical": "BASIS_VRP",
     "verdict": "POSITIVE_OOS_CANDIDATE", "oos_sharpe": "1.9111"},
    {"rank": "4", "strategy_id": "BRAND_NEW_POSITIVE", "name": "A strategy with no rail mapped", "vertical": "CRYPTO_TREND",
     "verdict": "POSITIVE_OOS_CANDIDATE", "oos_sharpe": "1.0000"},
    {"rank": "13", "strategy_id": "FUNDING_EXTREME_SQUEEZE_CONTRA", "name": "Failing one", "vertical": "FUNDING_CARRY",
     "verdict": "NEGATIVE_OR_FAIL", "oos_sharpe": "-0.0071"},
]}
LEDGER = {"snapshot_sha256": "c" * 64, "summary": {"by_performance_verdict": {
    "AWAITING_EXTERNAL_VENUE_DATA": 16, "LIVE_PAPER_POSITIVE": 8, "UNINITIALIZED_NO_TELEMETRY_YET": 1}}}


def _ladder(manifest: dict = MANIFEST, cherry: Any = CHERRY, ledger: Any = LEDGER) -> dict:
    return L.build_turn_on_ladder(copy.deepcopy(manifest), copy.deepcopy(cherry), copy.deepcopy(ledger))


def _stage(lad: dict, sid: str) -> dict:
    return next(s for s in lad["stages"] if s["stage_id"] == sid)


def _ids(stage: dict) -> list[str]:
    return [r["id"] for r in stage["rows"]]


def _walk(o: Any):
    yield o
    if isinstance(o, dict):
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


# ------------------------------------------------------------------------------------------------ 1. the pure builder
def test_stages_are_the_owners_order_and_every_row_says_what_is_unfinished_and_next():
    lad = _ladder()
    assert [s["stage_id"] for s in lad["stages"]] == list(L.STAGE_IDS) and len(L.STAGE_IDS) == 8
    rows = [r for s in lad["stages"] for r in s["rows"]]
    assert [r["order"] for r in rows] == list(range(1, len(rows) + 1))          # one global turn-on order, stage by stage
    known = {"ARMED", "READY_TO_ARM_AFTER_SOAK", "READY_TO_ARM", "TURNS_ON_WITH_CORE_PILOT", "ADVISORY_ONLY", "NEEDS_LANE_B_PROMOTION",
             "LOCKED_UNTIL_EARNED", "INCUBATING", "NEEDS_PAPER_BOOK", "NEEDS_VENUE_RAIL"}
    for r in rows:
        assert r["status"] in known and r["next_step"] and isinstance(r["unfinished"], list) and len(r["unfinished"]) <= 4, r
    assert lad["owner_rule"].startswith("Zero-collateral engines first") and lad["live_order_capable"] is False
    assert [s["state"] for s in lad["stages"]] == ["FIRST_TO_TURN_ON", "GAS_ONLY_NEXT", "GAS_ONLY_NEXT"] + [
        "LOCKED_UNTIL_EARLIER_STAGES_PROFIT"] * 5
    assert lad["current_stage"] == L.S1


def test_zero_collateral_engines_come_first_by_their_rollout_phase():
    lad = _ladder()
    s1, s2, s3 = (_stage(lad, s) for s in (L.S1, L.S2, L.S3))
    assert _ids(s1) == ["HYPEREVM_ATOMIC_FLASH_ARB", "mev_bot", "pga_gas_optimizer"]      # ready first, the advisory calibrator after
    st = {r["id"]: r for r in s1["rows"]}
    assert st["mev_bot"]["status"] == "READY_TO_ARM_AFTER_SOAK" and "24 h clean dry-run soak" in st["mev_bot"]["unfinished"]
    assert st["mev_bot"]["capital_note"] == "gas only: operator floor 0.15 HYPE" and st["mev_bot"]["capital_usd"] is None
    assert st["pga_gas_optimizer"]["status"] == "ADVISORY_ONLY" and st["HYPEREVM_ATOMIC_FLASH_ARB"]["status"] == "READY_TO_ARM"
    assert set(_ids(s2)) == {"SOLANA_DEX_ATOMIC_ARB", "sol_jito_bot"}
    sol = next(r for r in s2["rows"] if r["id"] == "sol_jito_bot")
    assert sol["status"] == "NEEDS_LANE_B_PROMOTION" and "telemetry sol jito bot: offline fixture or not run" in sol["unfinished"]
    fam = next(r for r in s2["rows"] if r["id"] == "SOLANA_DEX_ATOMIC_ARB")
    assert fam["status"] == "NEEDS_LANE_B_PROMOTION" and fam["evidence"]["paper_net_pnl_usd"] == "662.76"
    assert set(_ids(s3)) == {"sui_mev_bot", "stablecoin_depeg_bot"}                     # Week-2 expansion and the passive watchdog


def test_capital_stages_stay_locked_until_earlier_stages_profit_and_realized_profit_is_honest():
    lad = _ladder()
    assert lad["realized_live_profit_usd"] == "0.00" and "Nothing is armed" in lad["realized_live_profit_note"]
    s4 = _stage(lad, L.S4)
    assert _ids(s4) == ["CROSS_VENUE_FUNDING_ARB", "SPOT_PERP_BASIS_CARRY_DN"]           # same readiness: the one with paper profit first
    basis = next(r for r in s4["rows"] if r["id"] == "SPOT_PERP_BASIS_CARRY_DN")
    assert basis["evidence"]["oos_sharpe"] == "9.88" and basis["evidence"]["in_current_basket"] is True
    assert any("above 3" in u for u in basis["unfinished"])                              # high Sharpe is a bug until proven
    xv = next(r for r in s4["rows"] if r["id"] == "CROSS_VENUE_FUNDING_ARB")
    assert xv["capital_usd"] == "5000.00" and xv["status"] == "NEEDS_LANE_B_PROMOTION"
    assert "Lane B PR promoting apex/carry_exec to production" in xv["unfinished"]
    assert "S1-S3 realized profit" in s4["unlock_rule"]
    s5 = _stage(lad, L.S5)
    by = {r["id"]: r for r in s5["rows"]}
    assert by["HL_MAINNET_PILOT"]["status"] == "LOCKED_UNTIL_EARNED" and by["HL_MAINNET_PILOT"]["capital_usd"] == "30000.00"
    assert by["XYZ_WEEKEND_GAP_FADE_FILTERED"]["status"] == "TURNS_ON_WITH_CORE_PILOT" and "OI_CROWDING_SQUEEZE" in by
    assert _ids(_stage(lad, L.S6)) == ["HL_MAINNET_TIER_2", "HL_MAINNET_TIER_3"]
    armed = copy.deepcopy(MANIFEST)
    armed["summary"]["all_live_paths_currently_disarmed"] = False
    armed["core_funded_mainnet_track"]["mainnet_armed_file_present"] = True
    lad2 = _ladder(armed)
    assert lad2["realized_live_profit_usd"] is None and "live ledger" in lad2["realized_live_profit_note"]
    assert next(r for r in _stage(lad2, L.S5)["rows"] if r["id"] == "HL_MAINNET_PILOT")["status"] == "ARMED"


def test_only_positive_out_of_sample_strategies_are_placed_and_the_rest_are_counted():
    lad = _ladder()
    placed = {r["id"] for s in lad["stages"] for r in s["rows"]}
    assert "FUNDING_EXTREME_SQUEEZE_CONTRA" not in placed and "LIQUIDATION_REBOUND" not in placed
    assert lad["summary"]["failing_oos_strategies_not_placed"] == 1 and lad["summary"]["auto_blocked_bleeders_not_placed"] == 1
    assert lad["summary"]["positive_oos_max_profit_strategies"] == 4
    new = next(r for r in _stage(lad, L.S7)["rows"] if r["id"] == "BRAND_NEW_POSITIVE")
    assert new["status"] == "NEEDS_PAPER_BOOK" and new["venue"] == "no rail mapped yet"            # never hidden, never given a rail
    s8 = _stage(lad, L.S8)
    assert {"BVOL_VRP_SHORT_STRADDLE_HEDGED", "POLYMARKET_EVENT_ALPHA"} <= set(_ids(s8))
    assert next(r for r in s8["rows"] if r["id"] == "BVOL_VRP_SHORT_STRADDLE_HEDGED")["status"] == "NEEDS_VENUE_RAIL"
    s7 = _stage(lad, L.S7)
    fams = [r["id"] for r in s7["rows"] if r["kind"] == "FAMILY"]
    assert fams.index("FACTOR_RV_DISPERSION") < fams.index("MACRO_GOLD_TREND")           # paper profit before an idle family


def test_unmeasured_ledger_rows_are_listed_with_what_finishing_them_takes():
    um = {u["verdict"]: u for u in _ladder()["unmeasured_strategy_rows"]}
    assert set(um) == {"AWAITING_EXTERNAL_VENUE_DATA", "UNINITIALIZED_NO_TELEMETRY_YET"}         # a positive verdict is not "unfinished"
    assert um["AWAITING_EXTERNAL_VENUE_DATA"]["rows"] == "16" and um["AWAITING_EXTERNAL_VENUE_DATA"]["to_finish"]
    assert _ladder(ledger=None)["unmeasured_strategy_rows"] == []


def test_no_floats_anywhere_and_the_answer_is_strict_json():
    lad = _ladder()
    assert not [x for x in _walk(lad) if isinstance(x, float)]
    json.dumps(lad, allow_nan=False)
    assert all(Decimal(r["capital_usd"]) >= 0 for s in lad["stages"] for r in s["rows"] if r["capital_usd"])


def test_without_evidence_artifacts_the_ladder_still_orders_the_fleet_and_families():
    lad = _ladder(cherry=None, ledger=None)
    assert lad["available"] is True and lad["summary"]["positive_oos_max_profit_strategies"] == 0
    assert lad["sources"]["max_profit_cherry_pick"]["verified"] is False and lad["sources"]["strategy_performance_ledger"]["verified"] is False
    assert "mev_bot" in _ids(_stage(lad, L.S1))


# ------------------------------------------------------------------------------------------------ 2. fail closed
def test_load_fails_closed_on_a_missing_or_unverified_manifest(tmp_path: Path):
    none = L.load_turn_on_ladder(tmp_path)
    assert none["available"] is False and none["status"] == "not_built" and none["live_order_capable"] is False
    st = tmp_path / "state"
    st.mkdir()
    (st / "tomorrow_launch_manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")       # a seal that does not verify
    bad = L.load_turn_on_ladder(tmp_path)
    assert bad["available"] is False and bad["status"] == "manifest_not_verified" and "stages" not in bad
    (st / "tomorrow_launch_manifest.json").write_text('{"schema": NaN}', encoding="utf-8")            # a NaN constant is never parsed
    assert L.load_turn_on_ladder(tmp_path)["status"] == "manifest_not_verified"


# ------------------------------------------------------------------------------------------------ 3. the real repo
def test_a_manifest_built_from_this_checkout_verifies_and_yields_the_ladder(tmp_path: Path):
    sdir = tmp_path / "state"
    sdir.mkdir()
    man = T.build_tomorrow_launch_manifest(ROOT, sdir, now_ms=NOW_MS)
    assert T.verify_tomorrow_launch_manifest(man)
    (sdir / "tomorrow_launch_manifest.json").write_text(json.dumps(man), encoding="utf-8")
    (sdir / "max_profit_cherry_pick.json").write_text(json.dumps(CHERRY), encoding="utf-8")         # an unsealed cherry-pick: dropped
    lad = L.load_turn_on_ladder(tmp_path)
    assert lad["available"] is True and lad["sources"]["tomorrow_launch_manifest"]["verified"] is True
    assert lad["sources"]["max_profit_cherry_pick"]["verified"] is False
    assert not [r for s in lad["stages"] for r in s["rows"] if r["kind"] == "MAX_PROFIT_STRATEGY"]
    bots = [r for s in lad["stages"] for r in s["rows"] if r["kind"] == "ZERO_COLLATERAL_BOT"]
    assert len(bots) == len(man["zero_collateral_launch_fleet"]["bots"]) == 11
    assert next(r for r in bots if r["id"] == "mev_bot")["status"] == "READY_TO_ARM_AFTER_SOAK"
    # Post-PR-#428: unified 19/21 signed OMS launch posture is live, and switches are never disarm evidence, so every live path is disarmed.
    assert man["summary"]["all_live_paths_currently_disarmed"] is True
    assert lad["realized_live_profit_usd"] == "0.00"
    assert "Nothing is armed" in lad["realized_live_profit_note"]
    json.dumps(lad, allow_nan=False)


# ------------------------------------------------------------------------------------------------ 4. invariants and owner-only placement
def test_module_is_paper_only_imports_no_live_code_and_writes_nothing():
    assert L.LIVE_ORDER_CAPABLE is False and L.PAPER_SHADOW_ONLY is True and L.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    mods = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + [a.name for n in ast.walk(tree)
                                                                                         if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in mods if m == "apex.live" or m.startswith("apex.live.")]
    assert not {"requests", "socket", "subprocess", "urllib", "http"} & {m.split(".")[0] for m in mods}
    writes = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in {"write_text", "write_bytes", "unlink", "rename",
                                                                                              "mkdir", "touch", "rmdir", "chmod"}]
    opens = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "open"]
    assert writes == [] and opens == []


def test_the_cockpit_carries_the_ladder_only_inside_the_owner_only_hub(tmp_path: Path):
    assert "live_launch_hub" in S.GM_OWNER_ONLY                    # the whole hub is dropped for every viewer (defense in depth)
    src = (ROOT / "apex" / "app" / "apex2_data.py").read_text(encoding="utf-8")
    hub = src[src.index("def _load_live_launch_hub("):]
    hub = hub[:hub.index("\ndef ", 10)]
    assert '"max_profit_turn_on_ladder": _load_turn_on_ladder_view(base)' in hub
    assert src.count('"max_profit_turn_on_ladder"') == 1          # never a top-level cockpit key (tests/test_server_viewer_hardening.py)
    view = A2._load_turn_on_ladder_view(tmp_path)
    assert view["available"] is False and view["status"] == "not_built"
    assert A2._load_turn_on_ladder_view(tmp_path) == view          # cached on the three sources' stat


# ------------------------------------------------------------------------------------------------ 5. the UI
def test_the_card_is_first_on_the_alpha_engines_tab_escaped_and_owner_only():
    js = APP_JS.read_text(encoding="utf-8")
    body = js[js.index("function turnOnLadderHtml()"):js.index("function stacksHtml()")]
    assert 'if (VIEWER || isLicensed()) return "";' in body and "live_launch_hub" in body and "max_profit_turn_on_ladder" in body
    stacks_body = js[js.index("function stacksHtml()"):]
    assert "${ladder}${w51}${organizer}" in stacks_body and stacks_body.count("return `${ladder}${w51}${organizer}") == 2
    for field in ("r.name", "r.venue", "r.capital_note", "r.next_step", "st.title", "st.unlock_rule", "u.to_finish", "L.owner_rule"):
        assert f"esc({field}" in body, field                       # every dynamic field goes through esc() (CSP 'self', no injection)
    assert "innerHTML" not in body and "eval(" not in body


def _ladder_fixture() -> dict:
    lad = _ladder()
    row = next(r for s in lad["stages"] for r in s["rows"] if r["id"] == "SOLANA_DEX_ATOMIC_ARB")
    row["name"], row["next_step"] = XSS, XSS                       # hostile text from a compromised artifact renders as text
    return {"grand_main_stack": {"live_launch_hub": {"available": True, "max_profit_turn_on_ladder": lad}}}


def test_playwright_strategy_page_ladder_desktop_and_mobile_owner_and_viewer():
    pw = pytest.importorskip("playwright.sync_api")
    from tests.test_wave40e_frontend_firewall_and_perf import INDEX, _go, _no_overflow
    from tests.test_wave42f_v22_2_final_capstone import _ctx, _overview_with, _WireStub

    stub = _WireStub(_overview_with({"schema": "apex.frontier_engines_v22_1.v1", "version": V.VERSION, "available": False}))
    H = stub.httpd.RequestHandlerClass
    orig = H.do_GET
    state = {"role": "owner"}
    cockpit, tpl = _ladder_fixture(), INDEX.read_text(encoding="utf-8")

    def do_get(self):  # noqa: ANN001 - the stub's handler
        path = urlparse(self.path).path
        if path in ("/", "/v2", "/v2/"):
            page = (tpl.replace("{{TOKEN}}", "test-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", state["role"])
                    .replace("{{WHO}}", state["role"]))
            return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/cockpit":
            return self._json(200, cockpit if state["role"] == "owner" else {"grand_main_stack": {}})
        if path == "/api/strategies":
            return self._json(200, {"rows": {}, "stacks": [], "dynamic": {}, "desk": {}})
        return orig(self)

    H.do_GET = do_get
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    state["role"] = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/strategies/stacks")
                    page.wait_for_selector('[data-turn-on-ladder="1"]', state="visible", timeout=20000)
                    card = page.locator('[data-turn-on-ladder="1"]')
                    assert card.locator("[data-ladder-stage]").count() == 8 and card.locator("[data-ladder-unmeasured]").count() == 1
                    txt = card.inner_text()
                    assert "Realized live profit so far: $0.00" in txt and "Zero collateral: HyperEVM" in txt
                    assert XSS in txt and page.evaluate("() => window.__pwned") is None              # shown as text, never run
                    assert card.locator("img").count() == 0
                    first = page.locator("#view [data-turn-on-ladder], #view [data-v21-14-strategy-organizer]").first
                    assert first.get_attribute("data-turn-on-ladder") == "1"                        # the ladder is first on the tab
                    _no_overflow(page, f"{label} owner strategies/stacks ladder")
                    assert errors == [] and [f for f in errors.failed_requests if "/api/stream" not in f] == [], f"{label}: {errors}"
                    ctx.close()

                    state["role"] = "viewer"
                    ctx, page, errors = _ctx(browser, vp)
                    _go(page, stub.url, "#/strategies/stacks")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(1500)
                    assert page.locator('[data-turn-on-ladder="1"]').count() == 0, f"{label} viewer sees the owner's ladder"
                    ctx.close()

                    state["role"] = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _go(page, stub.url, "#/strategies/stacks")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(1500)
                    assert page.locator('[data-turn-on-ladder="1"]').count() == 0, f"{label} APEX TERMINAL sees the owner's ladder"
                    ctx.close()
            finally:
                browser.close()
    finally:
        H.do_GET = orig
        stub.close()
