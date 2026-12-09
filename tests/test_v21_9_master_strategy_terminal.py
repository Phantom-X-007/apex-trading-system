"""Wave 23-E tests: v21.9.0 10-Desk Master Strategy Command Board & Live R1 USD Rate Map."""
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
from apex.ground_truth import thermal_and_onchain as gt
from apex.intel_aggregator import (
    _FEEDS,
    _MASTER_STRATEGY_FEEDS,
    _SOLANA_SPEED_FEEDS,
    _ZERO_CAP_FEEDS,
    aggregate_institutional_intel,
    verify_intel_summary,
)
from apex.liq_desk import cascade_and_radar as liq
from apex import weather_markets as wx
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
WAVE16_32_FEEDS = frozenset(_FEEDS) - frozenset(_MASTER_STRATEGY_FEEDS) - frozenset(_SOLANA_SPEED_FEEDS)

EXPECTED_TEN_DESK_IDS = [
    "trend",
    "carry",
    "fade_shocks",
    "meme",
    "liq_oracle",
    "rate",
    "ground_truth",
    "session",
    "prediction_weather",
    "flow_detective",
]


def _resign_feed(name: str, doc: dict) -> None:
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
def calm_32(full_sample):
    docs = {k: copy.deepcopy(full_sample[k]) for k in WAVE16_32_FEEDS}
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


# ------------------------------------------------------------------ 1. All 5 Master Strategy Feeds + Roll-up
def test_all_five_master_strategy_feeds_valid_fresh_and_board_rollup(calm_32, full_sample):
    assert len(_FEEDS) == 38
    assert len(_MASTER_STRATEGY_FEEDS) == 5
    assert all(_FEEDS[name].optional is True for name in _MASTER_STRATEGY_FEEDS)

    docs = copy.deepcopy(calm_32)
    for name in _MASTER_STRATEGY_FEEDS:
        docs[name] = copy.deepcopy(full_sample[name])

    result = aggregate_institutional_intel(docs, now_ms=NOW)
    assert verify_intel_summary(result)
    assert result["defcon"] == "DEFCON_5_CALM"
    assert result["risk_score"] == "0"
    for name in _MASTER_STRATEGY_FEEDS:
        assert result["upstreams"][name]["status"] == "OK"
        assert result["upstreams"][name]["integrity"] == "VERIFIED"
        assert len(result["upstreams"][name]["sha12"]) == 12

    md = result["master_desks_board"]
    assert md["schema"] == "apex.master_desks_board.v1"
    assert md["paper_shadow_only"] is True and md["live_order_capable"] is False
    assert md["active_feeds_count"] == 5 and md["total_feeds_count"] == 5
    assert md["healthy_feeds_count"] == 5 and md["invalid_feeds_count"] == 0

    # Live R1 USD Rate Map assertions
    rm = md["usd_rate_map"]
    assert rm["status"] == "OK" and rm["feed_backed"] is True
    assert rm["cheapest_borrow_venue"] == "cboe_spx"
    assert Decimal(rm["cheapest_borrow_apr_pct"]) > 0
    assert rm["highest_yield_venue"] == "hyperliquid"
    assert Decimal(rm["highest_yield_apr_pct"]) > Decimal(rm["cheapest_borrow_apr_pct"])
    assert Decimal(rm["net_rate_edge_pct"]) > Decimal("4.00")
    assert rm["clears_rate_arb_bar"] is True
    assert rm["box_stress_regime"] == "NORMAL"
    assert Decimal(rm["box_stress_bp"]) > 0
    venues = {r["venue"] for r in rm["rows"]}
    assert {"cboe_spx", "deribit", "us_treasury", "ny_fed", "aave_v3", "morpho", "kamino", "ethena", "hyperliquid", "binance"} <= venues
    assert any(r["highlight"] == "CHEAPEST_BORROW" for r in rm["rows"])
    assert any(r["highlight"] == "HIGHEST_YIELD" for r in rm["rows"])

    # 10-Desk Status Matrix assertions
    desks = md["desks"]
    assert [d["desk_id"] for d in desks] == EXPECTED_TEN_DESK_IDS
    assert all(d["feed_backed"] is True for d in desks)
    assert all(d["status"] == "OK" for d in desks)
    assert all(d["kill_switch"] == "READY" for d in desks)
    assert md["summary_counts"]["total_desks"] == 10
    assert md["summary_counts"]["kill_switch_ready_desks"] == 10
    assert md["summary_counts"]["alerting_desks"] == 0

    # Zero raw 64-hex feed digests leaked into summary JSON
    serialized = json.dumps(result)
    for name in _MASTER_STRATEGY_FEEDS:
        hf = _FEEDS[name].hash_field
        assert docs[name][hf] not in serialized


def test_in_memory_decimal_snapshots_verify_seamlessly(calm_32):
    """Direct in-memory Decimal dicts from liq_desk, ground_truth, and weather_markets verify identically."""
    docs = copy.deepcopy(calm_32)
    liq_frame = liq.build_offline_sample_timeline(base_now_ms=NOW)[0]
    docs["liq_oracle_desk"] = liq.evaluate_liq_desk_snapshot(
        liq_frame["positions"], liq_frame["market"], liq_frame["now_ms"],
        oracle_states=liq_frame["oracle_states"], fade_side=liq_frame["fade_side"],
    )
    gt_frame = gt.build_offline_sample_timeline(base_ts_ms=NOW)[0]
    docs["ground_truth_desk"] = gt.evaluate_ground_truth_snapshot(
        gt_frame["decision_ts_ms"],
        sites=gt_frame["sites"], thermal_observations=gt_frame["thermal_observations"],
        grid_signals=gt_frame["grid_signals"], unlock_inflows=gt_frame["unlock_inflows"],
        miner_snapshots=gt_frame["miner_snapshots"], stablecoin_mints=gt_frame["stablecoin_mints"],
        protocol_revenues=gt_frame["protocol_revenues"], cex_withdrawals=gt_frame["cex_withdrawals"],
    )
    wx_frame = wx.build_offline_sample_timeline(base_ts_ms=NOW)[0]
    docs["weather_markets"] = wx.price_weather_market(
        wx_frame["market"], wx_frame["forecasts"], wx_frame["decision_ts_ms"],
    )

    res = aggregate_institutional_intel(docs, now_ms=NOW)
    assert verify_intel_summary(res)
    for name in ("liq_oracle_desk", "ground_truth_desk", "weather_markets"):
        assert res["upstreams"][name]["status"] == "OK"
        assert res["upstreams"][name]["integrity"] == "VERIFIED"


# ------------------------------------------------------------------ 2. Fail-Closed Tests (All 5 Feeds)
@pytest.mark.parametrize("feed_name", _MASTER_STRATEGY_FEEDS)
def test_each_master_strategy_feed_fails_closed_on_corrupt_stale_future_unsafe(calm_32, full_sample, feed_name):
    feed = _FEEDS[feed_name]

    # 1. Corrupt hash -> INVALID (integrity)
    docs_bad = copy.deepcopy(calm_32)
    bad = copy.deepcopy(full_sample[feed_name])
    bad["tampered"] = True
    docs_bad[feed_name] = bad
    r_bad = aggregate_institutional_intel(docs_bad, now_ms=NOW)
    assert r_bad["upstreams"][feed_name]["status"] == "INVALID"
    assert r_bad["upstreams"][feed_name]["reason"] == "integrity"
    assert r_bad["master_desks_board"]["active_feeds_count"] == 0
    assert r_bad["master_desks_board"]["invalid_feeds_count"] == 1
    assert verify_intel_summary(r_bad)

    # 2. Stale timestamp -> INVALID (stale)
    docs_stale = copy.deepcopy(calm_32)
    stale = copy.deepcopy(full_sample[feed_name])
    stale[feed.clock] = NOW - feed.max_age_ms - 1
    _resign_feed(feed_name, stale)
    docs_stale[feed_name] = stale
    r_stale = aggregate_institutional_intel(docs_stale, now_ms=NOW)
    assert r_stale["upstreams"][feed_name]["status"] == "INVALID"
    assert r_stale["upstreams"][feed_name]["reason"] == "stale"
    assert verify_intel_summary(r_stale)

    # 3. Future timestamp -> INVALID (future)
    docs_fut = copy.deepcopy(calm_32)
    fut = copy.deepcopy(full_sample[feed_name])
    fut[feed.clock] = NOW + 1_000
    _resign_feed(feed_name, fut)
    docs_fut[feed_name] = fut
    r_fut = aggregate_institutional_intel(docs_fut, now_ms=NOW)
    assert r_fut["upstreams"][feed_name]["status"] == "INVALID"
    assert r_fut["upstreams"][feed_name]["reason"] == "future"

    # 4. Unsafe live_order_capable=True -> INVALID (unsafe_mode)
    docs_unsafe = copy.deepcopy(calm_32)
    unsafe = copy.deepcopy(full_sample[feed_name])
    unsafe["live_order_capable"] = True
    _resign_feed(feed_name, unsafe)
    docs_unsafe[feed_name] = unsafe
    r_unsafe = aggregate_institutional_intel(docs_unsafe, now_ms=NOW)
    assert r_unsafe["upstreams"][feed_name]["status"] == "INVALID"
    assert r_unsafe["upstreams"][feed_name]["reason"] == "unsafe_mode"


def test_secret_like_token_and_unsafe_flags_fail_closed(calm_32, full_sample):
    # Secret-like string under allow-listed `token` key in liq_oracle_desk and ground_truth_desk
    for name in ("liq_oracle_desk", "ground_truth_desk"):
        docs = copy.deepcopy(calm_32)
        bad = copy.deepcopy(full_sample[name])
        if name == "liq_oracle_desk":
            bad["o4_manipulation_radar"][0]["token"] = "sk-live-secret9876543210"
        else:
            bad["g2_onchain_thermal"]["unlock_cex_inflows"]["signals"]["ROTX"]["token"] = "ghp_superSecretToken123456"
        _resign_feed(name, bad)
        docs[name] = bad
        res = aggregate_institutional_intel(docs, now_ms=NOW)
        assert res["upstreams"][name]["status"] == "INVALID"
        assert res["upstreams"][name]["reason"] == "forbidden_key"
        assert "Secret" not in json.dumps(res) and "secret987" not in json.dumps(res)

    # meme_desk_live_armed=True rejected fail-closed
    docs_meme = copy.deepcopy(calm_32)
    armed = copy.deepcopy(full_sample["meme_shield_desk"])
    armed["meme_desk_live_armed"] = True
    _resign_feed("meme_shield_desk", armed)
    docs_meme["meme_shield_desk"] = armed
    res_meme = aggregate_institutional_intel(docs_meme, now_ms=NOW)
    assert res_meme["upstreams"]["meme_shield_desk"]["status"] == "INVALID"
    assert res_meme["upstreams"]["meme_shield_desk"]["reason"] == "unsafe_mode"

    # prohibits_price_pushing=False rejected fail-closed
    docs_liq = copy.deepcopy(calm_32)
    bad_hl1 = copy.deepcopy(full_sample["liq_oracle_desk"])
    bad_hl1["prohibits_price_pushing"] = False
    _resign_feed("liq_oracle_desk", bad_hl1)
    docs_liq["liq_oracle_desk"] = bad_hl1
    res_liq = aggregate_institutional_intel(docs_liq, now_ms=NOW)
    assert res_liq["upstreams"]["liq_oracle_desk"]["status"] == "INVALID"
    assert res_liq["upstreams"]["liq_oracle_desk"]["reason"] == "unsafe_mode"


def test_master_desk_risk_escalations_o4_crisis_killswitch_bankrun(calm_32, full_sample):
    # 1. O4 Mango/JELLY manipulation attack (frame 4) -> CRIT + O4_SELF_DEFENCE_NO_HOLD
    docs = copy.deepcopy(calm_32)
    attack_frame = liq.build_offline_sample_timeline(base_now_ms=NOW - 40_000)[4]
    docs["liq_oracle_desk"] = liq._canonicalize(liq.evaluate_liq_desk_snapshot(
        attack_frame["positions"], attack_frame["market"], attack_frame["now_ms"],
        oracle_states=attack_frame["oracle_states"], fade_side=attack_frame["fade_side"],
    ))
    # 2. Box-stress CRISIS
    crisis_rm = copy.deepcopy(full_sample["usd_rate_map"])
    crisis_rm["stress_gate"]["regime"] = "CRISIS"
    crisis_rm["stress_gate"]["box_over_tbill_bp"] = "145.00"
    crisis_rm["stress_gate"]["allow_new_borrowing"] = False
    crisis_rm["stress_gate"]["sleeve_leverage_multiplier"] = "0.25"
    _resign_feed("usd_rate_map", crisis_rm)
    docs["usd_rate_map"] = crisis_rm
    # 3. Meme Desk 5-loss kill switch tripped
    killed_meme = copy.deepcopy(full_sample["meme_shield_desk"])
    killed_meme["summary"]["killed"] = True
    killed_meme["summary"]["consecutive_losses"] = 5
    _resign_feed("meme_shield_desk", killed_meme)
    docs["meme_shield_desk"] = killed_meme
    # 4. Ground-Truth CEX bank-run alert
    bankrun_gt = copy.deepcopy(full_sample["ground_truth_desk"])
    bankrun_gt["g2_onchain_thermal"]["cex_reserve_withdrawals"]["bank_run_alert_exchanges"] = ["badcex"]
    _resign_feed("ground_truth_desk", bankrun_gt)
    docs["ground_truth_desk"] = bankrun_gt

    res = aggregate_institutional_intel(docs, now_ms=NOW)
    assert verify_intel_summary(res)
    for name in ("liq_oracle_desk", "usd_rate_map", "meme_shield_desk", "ground_truth_desk"):
        assert res["upstreams"][name]["status"] == "CRIT"
    assert {"O4_MANIPULATION_SELF_DEFENCE", "BOX_STRESS_CRISIS", "MEME_DESK_KILL_SWITCH", "GROUND_TRUTH_CEX_BANK_RUN"} <= set(res["risk_signals"])
    by_id = {d["desk_id"]: d for d in res["master_desks_board"]["desks"]}
    assert by_id["liq_oracle"]["posture"] == "O4_SELF_DEFENCE_NO_HOLD"
    assert by_id["liq_oracle"]["kill_switch"] == "SELF_DEFENCE_LOCK"
    assert by_id["rate"]["posture"] == "BOX_STRESS_CRISIS"
    assert by_id["rate"]["kill_switch"] == "BORROW_LOCKED"
    assert by_id["meme"]["posture"] == "KILL_SWITCH_TRIPPED"
    assert by_id["meme"]["kill_switch"] == "TRIPPED"
    assert by_id["ground_truth"]["posture"] == "CEX_BANK_RUN_ALERT"


# ------------------------------------------------------------------ 3. 100% Backward Compatibility (10, 26, 32)
def test_backward_compatibility_10_26_and_32_feed_callers(calm_32):
    for label, keys in (
        ("10-feed", LEGACY_10_FEEDS),
        ("26-feed", WAVE11_26_FEEDS),
        ("32-feed", WAVE16_32_FEEDS),
    ):
        subset = {k: calm_32[k] for k in keys}
        res = aggregate_institutional_intel(subset, now_ms=NOW)
        assert res["defcon"] == "DEFCON_5_CALM", label
        assert res["risk_score"] == "0", label
        assert res["master_desks_board"]["active_feeds_count"] == 0, label
        assert res["master_desks_board"]["usd_rate_map"]["feed_backed"] is False, label
        assert len(res["master_desks_board"]["desks"]) == 10, label
        for name in _MASTER_STRATEGY_FEEDS:
            assert res["upstreams"][name]["status"] == "MISSING"
            assert res["upstreams"][name]["reason"] == "absent"
        assert verify_intel_summary(res)


# ------------------------------------------------------------------ 4. refresh_all_intel.py --sample & data.py Loader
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
    assert doc["master_desks_board"]["active_feeds_count"] == 5
    assert doc["master_desks_board"]["usd_rate_map"]["feed_backed"] is True
    assert len(doc["master_desks_board"]["desks"]) == 10

    loaded = D.intel_summary_snapshot(summary_path)
    assert loaded["available"] is True and loaded["present"] is True
    assert "master_desks_board" in loaded
    md = loaded["master_desks_board"]
    assert md["schema"] == "apex.master_desks_board.v1"
    assert md["active_feeds_count"] == 5
    assert md["usd_rate_map"]["cheapest_borrow_venue"] == "cboe_spx"
    assert md["usd_rate_map"]["highest_yield_venue"] == "hyperliquid"
    assert len(md["usd_rate_map"]["rows"]) >= 10
    assert [d["desk_id"] for d in md["desks"]] == EXPECTED_TEN_DESK_IDS
    assert json.dumps(loaded, allow_nan=False)


# ------------------------------------------------------------------ 5. Version Sync, CSP 'self', JS Syntax
def test_version_sync_csp_self_and_js_syntax():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)
    # Also audit app.js with the repo's official static CSP/XSS security audit
    from apex import security_audit as SA
    sa_res = SA.run_audit(ROOT)
    assert sa_res["ok"] is True, sa_res

    node = shutil.which("node")
    if node:
        for js_file in (SW_JS, V2 / "intel_workbench.js", V2 / "app.js", V2 / "frontier_viz.js"):
            r = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, f"{js_file.name}: {r.stderr}"


# ------------------------------------------------------------------ 6. Node VM UI Render, Fallbacks, Command Bar & XSS
MASTER_DESK_VM_SCRIPT = r"""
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
T.UI.mdTab = "rates";
const ratesOnlyHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.UI.mdTab = "desks";
const desksOnlyHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
T.UI.mdTab = "all";
const emptyHtml = T.intelWorkbenchHtml({}, { at: now, cached: false });
const dirtyHtml = ctx.window.ApexIntelWorkbench.renderMasterDesksBoardHtml(fx["dirty_md"], { mdTab: "all" });

const queryTop = (q) => {
  document.querySelector("#cmdk-input").value = q;
  T.CMD.sel = 0;
  T.cmdFilter();
  return T.CMD.items[0] || null;
};

process.stdout.write(JSON.stringify({
  version: ctx.window.ApexIntelWorkbench.version,
  liveHtml,
  ratesOnlyHtml,
  desksOnlyHtml,
  emptyHtml,
  dirtyHtml,
  cmdDesks: queryTop("DESKS"),
  cmdRates: queryTop("RATES"),
  cmdBox: queryTop("BOX"),
  cmdMeme: queryTop("MEME"),
  cmdWeather: queryTop("WEATHER"),
  cmdGround: queryTop("GROUND"),
  cmdSessions: queryTop("SESSIONS"),
}));
"""


def test_master_desks_board_ui_render_fallback_cmdk_and_xss(tmp_path, full_sample):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    summary = aggregate_institutional_intel(full_sample, now_ms=NOW, input_mode="offline-sample")
    sum_p = tmp_path / "intel_summary.json"
    sum_p.write_text(json.dumps(summary), encoding="utf-8")
    loaded_sum = D.intel_summary_snapshot(sum_p)

    xss = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'
    dirty_md = {
        "master_desks_board": {
            "active_feeds_count": 5,
            "total_feeds_count": 5,
            "usd_rate_map": {
                "status": xss,
                "feed_backed": True,
                "cheapest_borrow_venue": xss,
                "cheapest_borrow_instrument": xss,
                "cheapest_borrow_apr_pct": 5.325,
                "highest_yield_venue": xss,
                "highest_yield_instrument": xss,
                "highest_yield_apr_pct": 16.92,
                "net_rate_edge_pct": 11.595,
                "box_stress_bp": 39.37,
                "box_stress_regime": xss,
                "allow_new_borrowing": True,
                "clears_rate_arb_bar": True,
                "rows": [
                    {
                        "rank": 1, "quote_id": xss, "category": xss, "venue": f"javascript:alert(9) {xss}",
                        "instrument": xss, "tenor": xss, "borrow_apr_pct": 5.325, "lend_carry_apr_pct": 3.865,
                        "cost_drag_apr_pct": 0.73, "available_liquidity_usd": 5000000, "is_offshore": False,
                        "highlight": "CHEAPEST_BORROW",
                    },
                ],
            },
            "desks": [
                {
                    "desk_id": "meme", "name": xss, "mnemonic": xss, "modules": xss, "venues": xss,
                    "mode": xss, "status": xss, "posture": xss, "kill_switch": xss, "headline_metric": xss,
                    "feed_backed": True,
                },
            ],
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
        "dirty_md": dirty_md,
    }
    fx_p = tmp_path / "md_fx.json"
    fx_p.write_text(json.dumps(fx), encoding="utf-8")
    vm_p = tmp_path / "md_vm.js"
    vm_p.write_text(MASTER_DESK_VM_SCRIPT, encoding="utf-8")

    proc = subprocess.run(
        [node, str(vm_p), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(fx_p), "viewer"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    )
    out = json.loads(proc.stdout)
    assert out["version"] == "26.10.2"

    # Live feed-backed render
    live_html = out["liveHtml"]
    assert 'data-master-desks-board="1"' in live_html
    assert 'data-md-rate-map="1"' in live_html
    assert 'data-md-rate-table="1"' in live_html
    assert 'data-md-desk-matrix="1"' in live_html
    assert "5/5 FEEDS" in live_html
    assert "Cheapest Money vs Most Expensive Money" in live_html
    assert "cboe_spx" in live_html and "hyperliquid" in live_html and "deribit" in live_html
    assert "CHEAPEST MONEY" in live_html and "MOST EXPENSIVE" in live_html
    for desk_id in EXPECTED_TEN_DESK_IDS:
        assert f'data-md-desk="{desk_id}"' in live_html
    assert "NaN" not in live_html and "undefined" not in live_html
    assert "data-act=" not in live_html

    # Tab switching
    assert 'data-md-rate-map="1"' in out["ratesOnlyHtml"]
    assert 'data-md-desk-matrix="1"' not in out["ratesOnlyHtml"]
    assert 'data-md-desk-matrix="1"' in out["desksOnlyHtml"]
    assert 'data-md-rate-map="1"' not in out["desksOnlyHtml"]

    # Graceful offline fallback
    empty_html = out["emptyHtml"]
    assert 'data-master-desks-board="1"' in empty_html
    assert "OFFLINE FALLBACK" in empty_html
    assert "0/5 FEEDS" in empty_html
    for desk_id in EXPECTED_TEN_DESK_IDS:
        assert f'data-md-desk="{desk_id}"' in empty_html
    assert "NaN" not in empty_html and "undefined" not in empty_html

    # Command Bar shortcuts
    assert out["cmdDesks"]["focusSel"] == '[data-master-desks-board="1"]'
    assert out["cmdRates"]["focusSel"] == '[data-md-rate-map="1"]'
    assert out["cmdBox"]["focusSel"] == '[data-md-rate-table="1"]'
    assert out["cmdMeme"]["focusSel"] == '[data-md-desk="meme"]'
    assert out["cmdWeather"]["focusSel"] == '[data-md-desk="prediction_weather"]'
    assert out["cmdGround"]["focusSel"] == '[data-md-desk="ground_truth"]'
    assert out["cmdSessions"]["focusSel"] == '[data-md-desk="session"]'

    # Hostile XSS escaping audit
    parser = _StrictHtmlAudit()
    parser.feed(out["dirtyHtml"])
    assert "script" not in parser.tags and "img" not in parser.tags
    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"inline handler {attr} on <{tag}>"
        assert attr != "data-act"
        assert not (val and "javascript:" in val.lower())
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out["dirtyHtml"]
