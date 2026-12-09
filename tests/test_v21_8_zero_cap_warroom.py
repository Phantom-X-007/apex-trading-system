"""Wave 17-D tests: v21.8.0 Zero-Capital Extraction War-Room & Wave 12-16 Intel Wiring."""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path

import pytest

from apex.app import data as D
from apex.app import version as V
from apex.intel_aggregator import (
    _FEEDS,
    _MASTER_STRATEGY_FEEDS,
    _SOLANA_SPEED_FEEDS,
    _ZERO_CAP_FEEDS,
    aggregate_institutional_intel,
    verify_intel_summary,
)
from scripts import refresh_all_intel as refresh

NOW = 1_800_000_000_000
ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"

LEGACY_10_FEEDS = frozenset({
    "ops_sentinel", "telemetry_spine", "oev_oracle", "multi_exec", "vol_surface",
    "tca_report", "portfolio_risk", "onchain_flow", "tenant_entitlements", "catalog_manifest",
})
WAVE11_26_FEEDS = (
    frozenset(_FEEDS) - frozenset(_ZERO_CAP_FEEDS) - frozenset(_MASTER_STRATEGY_FEEDS) - frozenset(_SOLANA_SPEED_FEEDS)
)


def _resign_zero_cap(name: str, doc: dict) -> None:
    feed = _FEEDS[name]
    doc.pop(feed.hash_field, None)
    body = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    doc[feed.hash_field] = sha256(body.encode("utf-8")).hexdigest()


class _StrictHtmlAudit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag.lower())
        for k, v in attrs:
            self.attrs.append((tag.lower(), k.lower(), v))


@pytest.fixture(scope="module")
def full_sample():
    return refresh.offline_snapshots(NOW)


@pytest.fixture(scope="module")
def calm_26(full_sample):
    docs = {k: copy.deepcopy(full_sample[k]) for k in WAVE11_26_FEEDS}
    from tests.test_intel_aggregator import resign

    docs["ops_sentinel"].update(status="OK", errors=[], alerts=[], alert_count=0)
    docs["telemetry_spine"].update(errors=[], funding_spreads=[])
    docs["telemetry_spine"]["hip3_dislocations"]["markets"] = []
    docs["oev_oracle"]["summary"].update(status="OK", max_dispersion_bp="0")
    docs["oev_oracle"]["errors"] = []
    docs["vol_surface"]["summary"].update(regime="POSITIVE_GAMMA_PIN", term_structure_alert=False)
    docs["vol_surface"]["rejections"] = []
    docs["tca_report"]["summary"]["toxicity_alert"] = False
    docs["tca_report"]["rejections"] = []
    docs["portfolio_risk"]["summary"].update(
        risk_grade="A", survived_crises_count=7, crises_total=7, liquidation_vulnerable_venues=[],
    )
    docs["onchain_flow"]["summary"].update(
        status="OK", depeg_alerts=[], bank_run_alerts=[], utilization_crunch_alerts=[], tvl_exodus_alerts=[],
    )
    docs["multi_exec"]["warnings"] = []
    docs["sor_plan"]["summary"]["unfilled_order_count"] = 0
    docs["sor_plan"]["rejections"] = []
    docs["liq_squeeze_radar"]["summary"].update(status="OK", imminent_squeeze_count=0, long_cascade_count=0)
    for row in docs["liq_squeeze_radar"]["markets"]:
        row["regime"] = "BALANCED"
    docs["liq_squeeze_radar"]["rejections"] = []
    docs["sql_workbench"]["warnings"] = []
    docs["prediction_arb"]["summary"]["rejections"] = []
    docs["prime_admin"]["signoff_verdict"] = "READY_FOR_SIGNOFF"
    docs["prime_admin"]["reconciliation"].update(recon_status="CLEAN", crit_break_count=0)
    docs["prime_admin"]["accounting_errors"] = []
    docs["prime_admin"]["rejections"] = []
    docs["alpha_combiner"]["portfolio_metrics"].update(flatten_enforced=False, reduce_only_enforced=False)
    docs["alpha_combiner"]["rejections"] = []
    docs["regime_detector"].update(regime="TRENDING_CALM", fail_closed=False, turbulence_spike=False, rejections=[])
    docs["compliance_surveillance"]["summary"].update(
        compliance_verdict="CLEAR", wash_alerts=0, spoofing_alerts=0,
        marking_close_alerts=0, three_plane_breaches=0, blocked_openings=0,
    )
    docs["compliance_surveillance"]["surveillance_alerts"] = []
    docs["compliance_surveillance"]["rejections"] = []
    docs["treasury_yield"]["summary"].update(
        liquidity_floor_met=True, current_liquidity_floor_met=True, stressed_venues=[],
    )
    docs["treasury_yield"]["rejections"] = []
    docs["funding_basis"]["risk_warnings"] = []
    docs["mm_quoting"]["summary"].update(reduce_only_markets=0, risk_warning_count=0)
    docs["mm_quoting"]["risk_warnings"] = []
    docs["margin_tier"]["summary"]["worst_survival_grade"] = "SAFE"
    for sc in docs["margin_tier"]["cascade_stress"]["scenarios"]:
        sc["adl_triggered"] = False
    docs["margin_tier"]["risk_warnings"] = []
    docs["factor_hedge"]["mandate_breaches"] = []
    docs["factor_hedge"]["risk_warnings"] = []
    docs["venue_sla"]["summary"]["state_counts"].update(CIRCUIT_OPEN=0, REDUCE_ONLY=0, DEGRADED=0)
    docs["venue_sla"]["failover_plan"]["global_routing_halt"] = False
    for venue in docs["venue_sla"]["failover_plan"]["venues"]:
        venue["state"] = "PRIMARY"
    docs["venue_sla"]["alerts"] = []
    for row in docs["counterparty_credit"]["counterparties"]:
        row.update(credit_rating="AAA", withdrawals_halted=False)
    for act in docs["counterparty_credit"]["rebalance_plan"]["actions"]:
        act["action"] = "HOLD"
    docs["counterparty_credit"]["alerts"] = []
    docs["options_hedger"]["summary"].update(
        telemetry_valid=True, short_gamma_convexity_flag=False, high_pin_risk_count=0, watch_pin_risk_count=0,
    )
    docs["options_hedger"]["risk_warnings"] = []
    docs["options_hedger"]["pin_risk_alerts"] = []
    for name in docs.keys() - {"ops_sentinel", "catalog_manifest"}:
        resign(name, docs[name])
    return docs


# ------------------------------------------------------------------ 1. Intel Aggregator Wave 12-16 Feeds
def test_all_six_zero_cap_feeds_valid_fresh_and_warroom_rollup(calm_26, full_sample):
    assert len(_FEEDS) == 38
    assert len(_ZERO_CAP_FEEDS) == 6
    assert all(_FEEDS[name].optional is True for name in _ZERO_CAP_FEEDS)

    docs = copy.deepcopy(calm_26)
    for name in _ZERO_CAP_FEEDS:
        docs[name] = copy.deepcopy(full_sample[name])

    result = aggregate_institutional_intel(docs, now_ms=NOW)
    assert verify_intel_summary(result)
    assert result["defcon"] == "DEFCON_5_CALM"
    assert result["risk_score"] == "0"
    for name in _ZERO_CAP_FEEDS:
        assert result["upstreams"][name]["status"] == "OK"
        assert result["upstreams"][name]["integrity"] == "VERIFIED"
        assert len(result["upstreams"][name]["sha12"]) == 12

    zc = result["zero_capital_warroom"]
    assert zc["schema"] == "apex.zero_capital_warroom.v1"
    assert zc["paper_shadow_only"] is True and zc["live_order_capable"] is False
    assert zc["collateral_required_usd"] == "0"
    assert zc["active_feeds_count"] == 6 and zc["total_feeds_count"] == 6
    assert zc["healthy_feeds_count"] == 6 and zc["invalid_feeds_count"] == 0
    assert zc["monday_hyperevm_readiness"]["status"] == "READY_PREVIEW"
    assert zc["monday_hyperevm_readiness"]["mainnet_armed"] is False
    assert zc["monday_hyperevm_readiness"]["breaker_state"] == "RUNNING"
    assert zc["monday_hyperevm_readiness"]["crash_reserves_ok"] is True
    assert Decimal(zc["combined_daily_ev_usd"]) > 0

    venue_ids = [v["venue_id"] for v in zc["top_expansion_venues"]]
    assert venue_ids == ["hyperevm", "avalanche", "xlayer", "sui", "flare", "plasma", "robinhood", "arc"]
    assert all(v["capital_required_usd"] == "0" for v in zc["top_expansion_venues"])
    by_id = {v["venue_id"]: v for v in zc["top_expansion_venues"]}
    assert by_id["hyperevm"]["chain_id"] == "999" and by_id["hyperevm"]["feed_backed"] is True
    assert by_id["avalanche"]["chain_id"] == "43114" and by_id["avalanche"]["feed_backed"] is True
    assert by_id["xlayer"]["chain_id"] == "196" and by_id["xlayer"]["feed_backed"] is True
    assert by_id["sui"]["feed_backed"] is True
    assert by_id["plasma"]["chain_id"] == "9745"

    sleeves = zc["sleeves"]
    assert sleeves["felix_cdp"]["status"] == "OK" and sleeves["felix_cdp"]["flash_loan_required"] is False
    assert Decimal(sleeves["felix_cdp"]["risk_adjusted_ev_usd"]) > 0
    assert sleeves["sui_ptb"]["status"] == "OK" and sleeves["sui_ptb"]["contracts_deployed_required"] == 0
    assert Decimal(sleeves["sui_ptb"]["expected_net_ev_usd"]) > 0
    assert sleeves["quiet_day_yield"]["status"] == "OK"
    assert Decimal(sleeves["quiet_day_yield"]["daily_expected_net_usd"]) > 0
    assert sleeves["firepit_preliq_evc"]["status"] == "OK"
    assert Decimal(sleeves["firepit_preliq_evc"]["daily_expected_net_usd"]) > 0

    # Zero raw 64-hex feed digests leaked into summary JSON
    serialized = json.dumps(result)
    for name in _ZERO_CAP_FEEDS:
        hf = _FEEDS[name].hash_field
        assert docs[name][hf] not in serialized


@pytest.mark.parametrize("feed_name", _ZERO_CAP_FEEDS)
def test_each_zero_cap_feed_fails_closed_on_stale_and_corrupt_hash(calm_26, full_sample, feed_name):
    feed = _FEEDS[feed_name]

    # 1. Corrupt hash -> INVALID (integrity)
    docs_bad_hash = copy.deepcopy(calm_26)
    bad = copy.deepcopy(full_sample[feed_name])
    bad["paper_shadow_only"] = True  # mutate a value without re-signing? use an existing key
    if "summary" in bad and isinstance(bad["summary"], dict):
        first_k = next(iter(bad["summary"]))
        bad["summary"][first_k] = "tampered-value"
    else:
        bad["zero_capital_required"] = False
    docs_bad_hash[feed_name] = bad
    res_hash = aggregate_institutional_intel(docs_bad_hash, now_ms=NOW)
    assert res_hash["upstreams"][feed_name]["status"] == "INVALID"
    assert res_hash["upstreams"][feed_name]["reason"] == "integrity"
    assert res_hash["zero_capital_warroom"]["active_feeds_count"] == 0
    assert res_hash["zero_capital_warroom"]["invalid_feeds_count"] == 1
    assert verify_intel_summary(res_hash)

    # 2. Stale timestamp -> INVALID (stale)
    docs_stale = copy.deepcopy(calm_26)
    stale = copy.deepcopy(full_sample[feed_name])
    stale[feed.clock] = NOW - feed.max_age_ms - 1
    _resign_zero_cap(feed_name, stale)
    docs_stale[feed_name] = stale
    res_stale = aggregate_institutional_intel(docs_stale, now_ms=NOW)
    assert res_stale["upstreams"][feed_name]["status"] == "INVALID"
    assert res_stale["upstreams"][feed_name]["reason"] == "stale"
    assert res_stale["zero_capital_warroom"]["active_feeds_count"] == 0
    assert verify_intel_summary(res_stale)

    # 3. Future timestamp -> INVALID (future)
    docs_future = copy.deepcopy(calm_26)
    future = copy.deepcopy(full_sample[feed_name])
    future[feed.clock] = NOW + 1_000
    _resign_zero_cap(feed_name, future)
    docs_future[feed_name] = future
    res_future = aggregate_institutional_intel(docs_future, now_ms=NOW)
    assert res_future["upstreams"][feed_name]["status"] == "INVALID"
    assert res_future["upstreams"][feed_name]["reason"] == "future"

    # 4. Unsafe live_order_capable=True -> INVALID (unsafe_mode)
    docs_unsafe = copy.deepcopy(calm_26)
    unsafe = copy.deepcopy(full_sample[feed_name])
    unsafe["live_order_capable"] = True
    _resign_zero_cap(feed_name, unsafe)
    docs_unsafe[feed_name] = unsafe
    res_unsafe = aggregate_institutional_intel(docs_unsafe, now_ms=NOW)
    assert res_unsafe["upstreams"][feed_name]["status"] == "INVALID"
    assert res_unsafe["upstreams"][feed_name]["reason"] == "unsafe_mode"


def test_multichain_rejects_string_seed_forbidden_key(calm_26, full_sample):
    docs = copy.deepcopy(calm_26)
    bad = copy.deepcopy(full_sample["multichain_venue_scorer"])
    bad["causality_proof"]["seed"] = "abandon ability able about above absent"
    _resign_zero_cap("multichain_venue_scorer", bad)
    docs["multichain_venue_scorer"] = bad
    res = aggregate_institutional_intel(docs, now_ms=NOW)
    assert res["upstreams"]["multichain_venue_scorer"]["status"] == "INVALID"
    assert res["upstreams"]["multichain_venue_scorer"]["reason"] == "forbidden_key"
    assert "abandon ability" not in json.dumps(res)


def test_backward_compatibility_10_feed_and_26_feed_callers(calm_26):
    # 10-feed legacy caller
    ten = {k: calm_26[k] for k in LEGACY_10_FEEDS}
    r10 = aggregate_institutional_intel(ten, now_ms=NOW)
    assert r10["defcon"] == "DEFCON_5_CALM" and r10["risk_score"] == "0"
    assert r10["zero_capital_warroom"]["active_feeds_count"] == 0
    assert r10["zero_capital_warroom"]["monday_hyperevm_readiness"]["status"] == "OFFLINE_NO_FEEDS"
    for name in _ZERO_CAP_FEEDS:
        assert r10["upstreams"][name]["status"] == "MISSING"
        assert r10["upstreams"][name]["reason"] == "absent"
    assert verify_intel_summary(r10)

    # 26-feed Wave 1-11 caller
    r26 = aggregate_institutional_intel(calm_26, now_ms=NOW)
    assert r26["defcon"] == "DEFCON_5_CALM" and r26["risk_score"] == "0"
    assert r26["zero_capital_warroom"]["active_feeds_count"] == 0
    assert r26["zero_capital_warroom"]["combined_daily_ev_usd"] == "0"
    for name in _ZERO_CAP_FEEDS:
        assert r26["upstreams"][name]["status"] == "MISSING"
    assert verify_intel_summary(r26)


def test_zero_cap_degraded_states_and_breaker_halt(calm_26, full_sample):
    docs = copy.deepcopy(calm_26)
    orch = copy.deepcopy(full_sample["zero_cap_orchestrator"])
    orch["summary"]["global_halt_active"] = True
    orch["summary"]["global_breaker_state"] = "HALT_PORTFOLIO_24H_CAP"
    orch["revert_breaker"]["global_halt_active"] = True
    _resign_zero_cap("zero_cap_orchestrator", orch)
    docs["zero_cap_orchestrator"] = orch

    res = aggregate_institutional_intel(docs, now_ms=NOW)
    assert res["upstreams"]["zero_cap_orchestrator"]["status"] == "CRIT"
    assert "ZERO_CAP_BREAKER_HALT" in res["risk_signals"]
    assert res["zero_capital_warroom"]["monday_hyperevm_readiness"]["status"] == "DEGRADED"
    assert verify_intel_summary(res)


# ------------------------------------------------------------------ 2. refresh_all_intel.py --sample & data.py loader
def test_refresh_sample_cli_and_data_loader_roundtrip(tmp_path):
    cmd = [
        sys.executable, "-X", "specialize=0", str(ROOT / "scripts" / "refresh_all_intel.py"),
        "--sample", "--state-dir", str(tmp_path), "--now-ms", str(NOW),
    ]
    proc = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert len(proc.stdout.splitlines()) == 5
    summary_path = tmp_path / "intel_summary.json"
    doc = json.loads(summary_path.read_text(encoding="utf-8"))
    assert verify_intel_summary(doc)
    assert len(doc["upstreams"]) == 38
    assert doc["zero_capital_warroom"]["active_feeds_count"] == 6
    assert doc["zero_capital_warroom"]["monday_hyperevm_readiness"]["status"] == "READY_PREVIEW"

    # Viewer-safe loader in apex/app/data.py preserves sanitized zero_capital_warroom
    loaded = D.intel_summary_snapshot(summary_path)
    assert loaded["available"] is True and loaded["present"] is True
    assert "zero_capital_warroom" in loaded
    zc_loaded = loaded["zero_capital_warroom"]
    assert zc_loaded["active_feeds_count"] == 6
    assert len(zc_loaded["top_expansion_venues"]) == 8
    assert zc_loaded["sleeves"]["sui_ptb"]["contracts_deployed_required"] == 0
    assert json.dumps(loaded, allow_nan=False)


# ------------------------------------------------------------------ 3. Version sync, CSP 'self', JS syntax
def test_version_sync_csp_self_and_js_syntax():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.1"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    # Strict CSP 'self' audit on modified static files
    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)

    node = shutil.which("node")
    if node:
        for js_file in (SW_JS, V2 / "intel_workbench.js", V2 / "app.js", V2 / "frontier_viz.js"):
            r = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, f"{js_file.name}: {r.stderr}"


# ------------------------------------------------------------------ 4. Node VM UI Render, Fallbacks, Command Bar & XSS
WARROOM_VM_SCRIPT = r"""
const fs = require("fs"), vm = require("vm");
const role = process.argv[5] || "viewer";
const el = (id) => ({
  id: id || "", innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
  children: [], dataset: {}, attrs: {},
  style: { setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; } },
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
  querySelector() { return null; }, querySelectorAll() { return []; },
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  addEventListener() {}, appendChild(c) { this.children.push(c); return c; },
  focus() {}, scrollIntoView() {}, showModal() { this.open = true; }, close() { this.open = false; }, remove() {},
});
const els = {}, docEl = el("html");
const document = {
  documentElement: docEl, createElement: (t) => el(t), body: el("body"), hidden: false, activeElement: null, title: "",
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || el(s))),
  querySelectorAll: () => [], addEventListener() {},
};
const store = {}, loc = { hash: "#/risk/limits", hostname: "127.0.0.1" };
const ctx = {
  document, window: { addEventListener() {}, location: loc }, location: loc, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Set, Map, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.window.document = document;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
vm.runInContext(fs.readFileSync(process.argv[3], "utf8") + "\n;globalThis.__T = { DATA, UI, PAGES, cmdFilter, CMD, intelWorkbenchHtml };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };

const liveHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.UI.zcTab = "venues";
const venuesOnlyHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.UI.zcTab = "sleeves";
const sleevesOnlyHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.UI.zcTab = "all";
const emptyHtml = T.intelWorkbenchHtml({}, { at: now, cached: false });
const dirtyHtml = ctx.window.ApexIntelWorkbench.renderZeroCapWarRoomHtml(fx["dirty_zc"], { zcTab: "all" });

const queryTop = (q) => {
  document.querySelector("#cmdk-input").value = q;
  T.CMD.sel = 0;
  T.cmdFilter();
  return T.CMD.items[0] || null;
};

process.stdout.write(JSON.stringify({
  version: ctx.window.ApexIntelWorkbench.version,
  liveHtml,
  venuesOnlyHtml,
  sleevesOnlyHtml,
  emptyHtml,
  dirtyHtml,
  cmdZerocap: queryTop("ZEROCAP"),
  cmdMev: queryTop("MEV"),
  cmdSui: queryTop("SUI"),
  cmdFelix: queryTop("FELIX"),
  cmdMultichain: queryTop("MULTICHAIN"),
}));
"""


def test_zero_cap_warroom_ui_render_fallback_cmdk_and_xss(tmp_path, full_sample):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    summary = aggregate_institutional_intel(full_sample, now_ms=NOW, input_mode="offline-sample")
    sum_p = tmp_path / "intel_summary.json"
    sum_p.write_text(json.dumps(summary), encoding="utf-8")
    loaded_sum = D.intel_summary_snapshot(sum_p)

    xss = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'
    dirty_zc = {
        "zero_capital_warroom": {
            "active_feeds_count": 6,
            "total_feeds_count": 6,
            "combined_daily_ev_usd": "1234.56",
            "monday_hyperevm_readiness": {
                "status": xss,
                "breaker_state": xss,
                "crash_reserves_ok": True,
                "total_budget_usd": "1000",
                "allocated_infra_usd": "625",
                "allocated_gas_usd": "294",
                "funded_venue_count": 7,
                "active_chain_count": 9,
                "deploy_now_venues": 8,
                "deploy_now_daily_ev_usd": "460",
            },
            "top_expansion_venues": [
                {
                    "venue_id": xss,
                    "name": f"javascript:alert(9) {xss}",
                    "chain_id": xss,
                    "daily_ev_range_usd": xss,
                    "observed_daily_ev_usd": "250",
                    "contract_status": xss,
                    "svr_status": xss,
                    "capital_required_usd": "0",
                    "role": xss,
                    "status": xss,
                    "feed_backed": True,
                },
            ],
            "sleeves": {
                "felix_cdp": {"status": xss, "actionable_troves": 4, "liquidatable_troves": 5, "risk_adjusted_ev_usd": "504", "liquidatable_debt_usd": "453300"},
                "sui_ptb": {"status": xss, "executable_count": 11, "deepbook_zero_fee_plans": 10, "expected_net_ev_usd": "1904", "lst_executable_count": 3, "liquidation_executable_count": 6, "bucket_usdb_executable_count": 2},
                "quiet_day_yield": {"status": xss, "executable_count": 9, "daily_expected_net_usd": "8179", "llamma_daily_ev_usd": "5645", "avantis_daily_ev_usd": "312"},
                "firepit_preliq_evc": {"status": xss, "executable_count": 9, "daily_expected_net_usd": "11243", "firepit_long_tail_alpha_usd": "5333", "keeper_algebra_daily_ev_usd": "1520", "morpho_preliq_exclusive_wins": 1, "euler_nonzero_subaccount_wins": 1, "algebra_fee_decay_wins": 2},
            },
        },
    }

    fx = {
        "/api/overview": {
            "health": {"bad": []}, "loops": [], "flags": [], "notices": [],
            "intel_workbench": {"overall_status": "OK", "present_count": 0, "total_verticals": 23, "intel_summary": loaded_sum},
        },
        "/api/runners": {"runners": []},
        "/api/desk": {"open": [], "trades": [], "closed": []},
        "/api/testnet/markets": {"rows": []},
        "/api/strategies": {"rows": {}},
        "/api/controls": {"jobs": []},
        "dirty_zc": dirty_zc,
    }
    fx_p = tmp_path / "zc_fx.json"
    fx_p.write_text(json.dumps(fx), encoding="utf-8")
    vm_p = tmp_path / "zc_vm.js"
    vm_p.write_text(WARROOM_VM_SCRIPT, encoding="utf-8")

    proc = subprocess.run(
        [node, str(vm_p), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(fx_p), "viewer"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    )
    out = json.loads(proc.stdout)
    assert out["version"] == "26.10.1"

    # Live feed-backed render
    live_html = out["liveHtml"]
    assert 'data-zero-cap-warroom="1"' in live_html
    assert 'data-zc-dual-track="1"' in live_html
    assert 'data-zc-venue-matrix="1"' in live_html
    assert 'data-zc-sleeves="1"' in live_html
    assert "6/6 FEEDS" in live_html
    assert "HyperEVM Zero-Capital MEV Kit v2.5" in live_html
    assert "Mainnet Strategy-Ready" in live_html
    for venue in ("HyperEVM", "Avalanche", "X Layer", "Sui", "Flare", "Plasma", "Robinhood", "Arc"):
        assert venue in live_html
    for chain in ("999", "43114", "196", "Zero-Contract PTB", "14", "9745", "4663", "5042"):
        assert chain in live_html
    assert "Felix CDP + Zombie Troves" in live_html
    assert "Sui DeepBook V3 + Instant-Unstake LST PTBs" in live_html
    assert "Curve PegKeeperV2" in live_html
    assert "Uniswap Firepit / Morpho PreLiq / Algebra Fee Decay" in live_html
    assert "NaN" not in live_html and "undefined" not in live_html
    assert "data-act=" not in live_html

    # Tab switching
    assert 'data-zc-venue-matrix="1"' in out["venuesOnlyHtml"]
    assert 'data-zc-sleeves="1"' not in out["venuesOnlyHtml"]
    assert 'data-zc-sleeves="1"' in out["sleevesOnlyHtml"]
    assert 'data-zc-venue-matrix="1"' not in out["sleevesOnlyHtml"]

    # Graceful offline/empty fallback
    empty_html = out["emptyHtml"]
    assert 'data-zero-cap-warroom="1"' in empty_html
    assert "OFFLINE FALLBACK" in empty_html
    assert "0/6 FEEDS" in empty_html
    assert "HyperEVM" in empty_html and "Arc" in empty_html
    assert "NaN" not in empty_html and "undefined" not in empty_html

    # Command Bar aliases
    assert out["cmdZerocap"]["focusSel"] == '[data-zero-cap-warroom="1"]'
    assert out["cmdMev"]["focusSel"] == '[data-zc-dual-track="1"]'
    assert out["cmdMultichain"]["focusSel"] == '[data-zc-venue-matrix="1"]'
    assert out["cmdFelix"]["focusSel"] == '[data-zc-sleeve="felix"]'
    assert out["cmdSui"]["focusSel"] == '[data-zc-sleeve="sui"]'

    # Hostile XSS escaping audit
    parser = _StrictHtmlAudit()
    parser.feed(out["dirtyHtml"])
    assert "script" not in parser.tags and "img" not in parser.tags
    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"inline handler {attr} on <{tag}>"
        assert attr != "data-act"
        assert not (val and "javascript:" in val.lower())
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out["dirtyHtml"]
