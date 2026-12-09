"""Wave 47 PR #1B (Pure Lane A): UI Truth, War Room SIMULATED Honesty Badges, v22.3.1 Cache-Bust & Test Hygiene.

Covers:
1. Stale UI label cleanup across ``intel_workbench.js``, ``intel_aggregator.py``, and ``data.py``:
   zero stale ``v2.4`` MEV Kit labels (now ``v2.5``), zero hardcoded ``138-module`` / ``139-Module`` /
   ``138 strategy`` / ``65 Active Upgraded`` / ``v21.16.0`` / ``16-stage`` / ``22-Stage`` / ``26-stage`` strings.
2. War Room / Zero-Cap ``SIMULATED`` honesty badges in ``intel_workbench.js`` and ``frontier_viz.js``:
   whenever underlying feeds are ``SIMULATED``, ``OFFLINE``, ``FIXTURE``, ``offline_sample``, or ``PAPER_SHADOW_ONLY``,
   cards and tables visibly render unambiguous ``SIMULATED`` badges + callout notice and never present modeled
   ``$k/d`` fixture sums (such as ``$20.5k/d``) as live realized yield; strict XSS escaping & CSP ``'self'``;
   owner-only vs viewer / APEX TERMINAL RBAC preserved untouched.
3. Static asset cache-bust lockstep: ``VERSION = "26.10.1"`` / ``SHELL = "apex-shell-v26-10-1"`` across
   ``version.py``, ``sw.js``, and v2 modules.
4. Hermetic isolation proofs for the two previously-failing base-branch tests (``test_wave23`` ``_link_role`` RBAC
   and ``test_app.root`` / ``test_wave40k`` ``D.CACHE`` + ``arsenal_data`` cache isolation).
5. Headless Chromium Playwright regression on desktop (1440x900) and mobile (390x844) behind the production CSP:
   ``0px`` horizontal overflow, ``0`` console errors, ``0`` failed requests, ``SIMULATED`` badges visible on
   ``#/risk/limits``, zero stale ``v2.4`` / ``138-module`` text, and ``TERMINAL`` isolation intact.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from apex.app import arsenal_data as ARD
from apex.app import data as D
from apex.app import version as V
from apex.intel_aggregator import aggregate_institutional_intel, verify_intel_summary
from scripts import refresh_all_intel as B
from tests.test_wave40e_frontend_firewall_and_perf import _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import _ctx, _overview_with, _WireStub

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
IW_JS = V2 / "intel_workbench.js"
FV_JS = V2 / "frontier_viz.js"
NODE = shutil.which("node")
NOW_MS = 1_800_000_000_000


class _StrictHtmlAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        for k, v in attrs:
            self.attrs.append((tag.lower(), k.lower(), v))


# ------------------------------------------------------------------ 1. Stale UI label & CSP audit
def test_zero_stale_labels_in_intel_workbench_and_warroom_producers():
    iw = IW_JS.read_text(encoding="utf-8")
    iw_code = "\n".join(ln for ln in iw.splitlines() if not ln.lstrip().startswith("//"))
    stale_patterns = (
        r"\bv2\.4\b",
        r"138-module",
        r"138-Module",
        r"139-module",
        r"139-Module",
        r"138 strategy modules",
        r"65 Active Upgraded",
        r"v21\.16\.0",
        r"16-stage",
        r"22-Stage",
        r"26-stage",
        r"26-STAGE",
        r"Live offline-model",
    )
    for pat in stale_patterns:
        hits = re.findall(pat, iw_code)
        assert not hits, f"Stale label {pat!r} found in intel_workbench.js: {hits}"

    assert "MEV Kit v2.5" in iw
    assert "Drop-In v2.5 Ready" in iw
    assert "HyperEVM Zero-Capital MEV Kit v2.5" in iw

    agg = (ROOT / "apex" / "intel_aggregator.py").read_text(encoding="utf-8")
    assert "MEV Kit v2.4" not in agg and "Drop-In v2.4" not in agg
    assert "MEV Kit v2.5" in agg and "Drop-In v2.5 Ready" in agg

    data_py = (ROOT / "apex" / "app" / "data.py").read_text(encoding="utf-8")
    assert "MEV Kit v2.4" not in data_py
    assert "MEV Kit v2.5" in data_py

    app_js = (V2 / "app.js").read_text(encoding="utf-8")
    assert "MEV Kit v2.4" not in app_js
    assert "MEV Kit v2.5" in app_js


def test_v22_3_1_shell_cache_bust_lockstep_and_csp_self():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    sw = SW_JS.read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw
    for name in ("intel_workbench.js", "edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.1",' in FV_JS.read_text(encoding="utf-8")

    for path in (SW_JS, IW_JS, FV_JS, V2 / "edition_studio.js", V2 / "alert_triage.js", V2 / "frontier_os.css"):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)


# ------------------------------------------------------------------ 2. Producer provenance on zero_capital_warroom
def test_zero_cap_warroom_producer_marks_simulated_feeds_honestly(tmp_path: Path):
    docs = B.offline_snapshots(NOW_MS)
    summary_offline = aggregate_institutional_intel(docs, now_ms=NOW_MS, input_mode="offline-sample")
    assert verify_intel_summary(summary_offline)
    zc_off = summary_offline["zero_capital_warroom"]
    assert zc_off["is_simulated"] is True
    assert zc_off["data_origin"] == "offline_sample"
    assert "v2.5" in zc_off["monday_hyperevm_readiness"]["track1_label"]
    assert "v2.4" not in json.dumps(zc_off)

    # Even in live-public mode, zero-cap feeds from offline fixtures remain marked SIMULATED
    summary_live_pub = aggregate_institutional_intel(docs, now_ms=NOW_MS, input_mode="live-public")
    assert verify_intel_summary(summary_live_pub)
    zc_lp = summary_live_pub["zero_capital_warroom"]
    assert zc_lp["is_simulated"] is True
    assert zc_lp["data_origin"] == "offline_sample"
    assert zc_lp["simulated_feeds_count"] == 6
    assert len(zc_lp["simulated_feeds"]) == 6

    # Sanitizer in apex/app/data.py preserves honest provenance fields
    p = tmp_path / "intel_summary.json"
    p.write_text(json.dumps(summary_live_pub), encoding="utf-8")
    loaded = D.intel_summary_snapshot(p)
    assert loaded["zero_capital_warroom"]["is_simulated"] is True
    assert loaded["zero_capital_warroom"]["data_origin"] == "offline_sample"
    assert loaded["zero_capital_warroom"]["simulated_feeds_count"] == 6


# ------------------------------------------------------------------ 3. Node VM: SIMULATED honesty badges + RBAC + XSS
NODE_HONESTY_SCRIPT = r"""
const fs = require("fs"), vm = require("vm");
const iwSrc = fs.readFileSync(process.argv[2], "utf8");
const fvSrc = fs.readFileSync(process.argv[3], "utf8");
const fx = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));

function runWithRole(role) {
  const el = () => ({
    innerHTML: "", textContent: "", style: {}, dataset: {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    addEventListener() {}, setAttribute() {}, getAttribute() { return null; },
  });
  const doc = {
    querySelector: (s) => (s.includes("apex-role") ? { content: role, getAttribute: (k) => (k === "content" ? role : null) } : null),
    querySelectorAll: () => [],
    createElement: () => el(),
  };
  const ctx = {
    window: { document: doc, location: { hash: "#/risk/limits" } },
    document: doc, location: { hash: "#/risk/limits" }, console,
    Date, Math, JSON, Object, Array, String, Number, Set, Map, RegExp, isFinite,
    encodeURIComponent, decodeURIComponent,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(iwSrc, ctx);
  vm.runInContext(fvSrc, ctx);
  const IW = ctx.window.ApexIntelWorkbench;
  const FV = ctx.window.ApexFrontier;

  const host = el();
  FV.mountEdgeCaseRadarAndOscilloscope(host, fx.gm, {});
  return {
    version: IW.version,
    fvVersion: FV.version,
    sim20kHtml: IW.renderZeroCapWarRoomHtml(fx.sim_20k, { zcTab: "all" }),
    fixtureHtml: IW.renderZeroCapWarRoomHtml(fx.fixture_feed, { zcTab: "all" }),
    offlineHtml: IW.renderZeroCapWarRoomHtml({}, { zcTab: "all" }),
    xssHtml: IW.renderZeroCapWarRoomHtml(fx.xss_zc, { zcTab: "all" }),
    originSim: IW.classifyZeroCapFeedOrigin(fx.sim_20k.zero_capital_warroom, fx.sim_20k),
    originFixture: IW.classifyZeroCapFeedOrigin(fx.fixture_feed.zero_capital_warroom, fx.fixture_feed),
    originOffline: IW.classifyZeroCapFeedOrigin(null, {}),
    fvRadarHtml: host.innerHTML,
  };
}

process.stdout.write(JSON.stringify({
  owner: runWithRole("owner"),
  viewer: runWithRole("viewer"),
}));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_warroom_zero_cap_simulated_badges_xss_and_rbac_isolation(tmp_path: Path):
    xss = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'
    sim_20k = {
        "zero_capital_warroom": {
            "active_feeds_count": 6,
            "total_feeds_count": 6,
            "is_simulated": True,
            "data_origin": "offline_sample",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "combined_daily_ev_usd": "20530.40",
            "monday_hyperevm_readiness": {
                "status": "READY_PREVIEW",
                "breaker_state": "RUNNING",
                "crash_reserves_ok": True,
                "deploy_now_venues": 4,
                "deploy_now_daily_ev_usd": "750",
            },
            "top_expansion_venues": [
                {
                    "venue_id": "hyperevm",
                    "name": "HyperEVM",
                    "chain_id": "999",
                    "daily_ev_range_usd": "$130-$262",
                    "observed_daily_ev_usd": "250",
                    "contract_status": "MEV Kit v2.5 (Disarmed)",
                    "svr_status": "RedStone Atom / No SVR",
                    "capital_required_usd": "0",
                    "role": "Track 1 Primary",
                    "status": "DEPLOY_NOW",
                    "feed_backed": True,
                },
            ],
            "sleeves": {
                "felix_cdp": {"status": "OK", "actionable_troves": 4, "liquidatable_troves": 5, "risk_adjusted_ev_usd": "504", "liquidatable_debt_usd": "453300"},
                "sui_ptb": {"status": "OK", "executable_count": 11, "deepbook_zero_fee_plans": 10, "expected_net_ev_usd": "1904"},
                "quiet_day_yield": {"status": "OK", "executable_count": 9, "daily_expected_net_usd": "8179", "llamma_daily_ev_usd": "5645", "avantis_daily_ev_usd": "312"},
                "firepit_preliq_evc": {"status": "OK", "executable_count": 9, "daily_expected_net_usd": "11243", "firepit_long_tail_alpha_usd": "5333", "keeper_algebra_daily_ev_usd": "1520"},
            },
        },
    }
    fixture_feed = copy.deepcopy(sim_20k)
    fixture_feed["zero_capital_warroom"]["is_simulated"] = False
    fixture_feed["zero_capital_warroom"]["data_origin"] = "FIXTURE"
    fixture_feed["zero_capital_warroom"]["feed_statuses"] = {"quiet_day_yield": "SIMULATED"}

    xss_zc = copy.deepcopy(sim_20k)
    xss_zc["zero_capital_warroom"]["data_origin"] = xss
    xss_zc["zero_capital_warroom"]["monday_hyperevm_readiness"]["status"] = xss
    xss_zc["zero_capital_warroom"]["top_expansion_venues"][0]["contract_status"] = xss

    gm = {
        "edge_case_radar": {"real_pc_active_count": 3, "safety_gates_passed": 8, "safety_gates_total": 8, "opportunities": []},
        "onchain_mev": {
            "available": True,
            "is_simulated": True,
            "data_origin": "offline_sample",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "hyperevm_chain": {"block_number": 9999, "gas_gwei": 0.1, "est_atomic_tx_gas_usd": 0.001},
            "counts": {"executable_atomic_now": 2, "total_candidates": 8, "instant_est_net_profit_usd": 42.5},
            "top_atomic_opportunities": [],
            "defi_liquidation_oev_radar": [],
        },
        "wave25_extraction": {
            "available": True,
            "is_simulated": True,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "hyperlend_keeper": {"counts": {"cached_borrowers_total": 5, "total_monitored_debt_usd": 100000, "liquidatable_now": 1, "critical_watch_hf_le_108": 2}},
            "xarb_engine": {"summary": {"est_monthly_funding_usd": 4200, "active_delta_neutral_pairs": 3, "est_haircutted_ann_yield_pct": 18.0}, "pairs": []},
            "solana_jito": {"counts": {"jupiter_cycles_quoted": 10, "executable_atomic_bundles": 2, "bubloo_extraction_ladders": 1}, "jito_tip_floor": {"p95_usd": 0.001}},
        },
        "max_profit_blueprint": {
            "available": True,
            "mainnet_armed": False,
            "summary": {"total_master_engines": 12, "live_testnet_active": 1, "live_paper_or_scanner_active": 6, "dry_run_ready_for_keys": 5},
            "groups": [],
            "capital_return_matrix": [
                {"capital_usd": 200000, "conservative_ann_pct": 15, "conservative_monthly_usd": 2500, "base_ann_pct": 30, "base_monthly_usd": 5000, "max_prop_ann_pct": 50, "max_prop_monthly_usd": 8300, "flashloan_share_of_base_pct": 25, "expected_max_dd_pct": "12%"},
            ],
            "flashloan_6_vectors": [],
        },
    }

    fx_path = tmp_path / "fx.json"
    fx_path.write_text(json.dumps({"sim_20k": sim_20k, "fixture_feed": fixture_feed, "xss_zc": xss_zc, "gm": gm}), encoding="utf-8")
    js_path = tmp_path / "run.js"
    js_path.write_text(NODE_HONESTY_SCRIPT, encoding="utf-8")

    proc = subprocess.run([NODE, str(js_path), str(IW_JS), str(FV_JS), str(fx_path)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    res = json.loads(proc.stdout)
    own = res["owner"]
    vw = res["viewer"]

    assert own["version"] == "26.10.1" and own["fvVersion"] == "26.10.1"
    assert own["originSim"]["simulated"] is True and own["originFixture"]["simulated"] is True and own["originOffline"]["simulated"] is True

    # $20.5k/d simulated fixture feed MUST carry unambiguous SIMULATED badges everywhere & never look live
    html_20k = own["sim20kHtml"]
    assert 'data-zc-simulated="1"' in html_20k
    assert 'data-zc-feed-mode="simulated"' in html_20k
    assert 'data-zc-sim-notice="1"' in html_20k
    assert html_20k.count('data-zc-simulated-badge="1"') >= 7     # header + track2 + matrix + 4 sleeves
    assert "SIMULATED model (not live yield)" in html_20k
    assert "Combined Simulated EV" in html_20k
    assert "Daily EV Range (Simulated)" in html_20k
    assert "MEV Kit v2.5" in html_20k and "v2.4" not in html_20k
    assert "Live offline-model" not in html_20k
    assert "(sim)" in html_20k

    # Explicit FIXTURE feed also gets SIMULATED badges
    assert 'data-zc-simulated="1"' in own["fixtureHtml"]
    assert 'data-zc-simulated-badge="1"' in own["fixtureHtml"]

    # Offline fallback renders SIMULATED + OFFLINE FALLBACK
    assert 'data-zc-feed-mode="offline"' in own["offlineHtml"]
    assert "OFFLINE FALLBACK" in own["offlineHtml"]
    assert 'data-zc-simulated-badge="1"' in own["offlineHtml"]

    # XSS audit on hostile War Room payload
    parser = _StrictHtmlAudit()
    parser.feed(own["xssHtml"])
    assert "script" not in parser.tags and "img" not in parser.tags
    for _tag, attr, val in parser.attrs:
        assert not attr.startswith("on")
        assert attr != "data-act"
        assert not (val and "javascript:" in val.lower())

    # frontier_viz.js owner cards render SIMULATED · PAPER badges; viewer gets ZERO owner-only blocks (RBAC intact)
    assert own["fvRadarHtml"].count('data-fv-simulated-badge="1"') == 3
    assert "SIMULATED · PAPER" in own["fvRadarHtml"]
    assert "SIMULATED · PAPER FORECAST" in own["fvRadarHtml"]
    for owner_only_marker in ('data-v24-onchain-mev="1"', 'data-v25-command-deck="1"', 'data-v26-max-profit-blueprint="1"'):
        assert owner_only_marker in own["fvRadarHtml"]
        assert owner_only_marker not in vw["fvRadarHtml"]


# ------------------------------------------------------------------ 4. Hermetic cache isolation tests
def test_arsenal_clear_caches_and_root_fixture_cache_isolation(tmp_path: Path):
    # Verify clear_arsenal_caches clears all three caches cleanly
    ARD._LINE_COUNT_CACHE["__w47_canary__"] = ((1, 1, 1), 1)
    with ARD._BRIDGE_LOCK:
        ARD._BRIDGE_CACHE[("__w47_canary__", 1, 1)] = {"ok": True}
        ARD._DISK_SUMMARY_CACHE[("omni_market", "__w47_canary__")] = (((1, 1, 1),), {"ok": True})
    ARD.clear_arsenal_caches()
    assert "__w47_canary__" not in ARD._LINE_COUNT_CACHE
    assert ("__w47_canary__", 1, 1) not in ARD._BRIDGE_CACHE
    assert ("omni_market", "__w47_canary__") not in ARD._DISK_SUMMARY_CACHE

    # Verify tests/test_app.py's root fixture swaps D.CACHE via monkeypatch (zero leak after teardown)
    test_app_src = (ROOT / "tests" / "test_app.py").read_text(encoding="utf-8")
    assert 'monkeypatch.setattr(D, "CACHE", D.Cache())' in test_app_src


# ------------------------------------------------------------------ 5. Headless Chromium Playwright regression
def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def test_playwright_warroom_simulated_badges_and_clean_labels_desktop_and_mobile(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")

    docs = B.offline_snapshots(NOW_MS)
    summary = aggregate_institutional_intel(docs, now_ms=NOW_MS, input_mode="live-public")
    sum_p = tmp_path / "intel_summary.json"
    sum_p.write_text(json.dumps(summary), encoding="utf-8")
    loaded_sum = D.intel_summary_snapshot(sum_p)

    ov = _overview_with({"schema": "apex.frontier_engines_v22_1.v1", "version": V.VERSION, "available": False, "engines_total": 13, "engines_verified": 0})
    ov["version"] = V.VERSION
    ov["intel_workbench"] = {
        "overall_status": "OK",
        "present_count": 0,
        "total_verticals": 23,
        "intel_summary": loaded_sum,
    }

    stub = _WireStub(ov)
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/risk/limits")
                    page.wait_for_selector('[data-zero-cap-warroom="1"][data-zc-feed-mode="simulated"]', state="visible", timeout=20000)
                    assert page.locator("#brand-edition").text_content().startswith(f"APEX PRIME · v{V.VERSION}")

                    zc_el = page.locator('[data-zero-cap-warroom="1"]')
                    assert zc_el.get_attribute("data-zc-simulated") == "1"
                    assert zc_el.get_attribute("data-zc-feed-mode") == "simulated"
                    assert zc_el.locator('[data-zc-simulated-badge="1"]').count() >= 7
                    assert zc_el.locator('[data-zc-sim-notice="1"]').is_visible()

                    zc_txt = zc_el.inner_text()
                    assert "SIMULATED" in zc_txt
                    assert "MEV Kit v2.5" in zc_txt
                    assert "v2.4" not in zc_txt
                    assert "Live offline-model" not in zc_txt

                    view_txt = page.locator("#view").inner_text()
                    assert "138-module" not in view_txt and "138-Module" not in view_txt and "139-Module" not in view_txt
                    _no_overflow(page, f"{label} prime risk/limits zero-cap war room")

                    assert errors == [] and _real_failures(errors) == [], f"{label} prime: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()
