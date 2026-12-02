"""Wave 39-E (Pure Lane A) tests: executive progressive-disclosure lenses and honest stale / simulated
alert cleanup across the dense sub-visualizers.

Covers `apex/app/static/v2/intel_workbench.js` (home-deck lenses, alert hygiene, deep drawers),
`war_room_viz.js` (3-second risk glance strip, live vs simulated crisis proof) and `frontier_viz.js`
(plain-English provenance header and deep drawers). Every behaviour is verified in a Node VM; the
legacy full ("all") output stays the default so the Wave 33/35/38 suites keep passing untouched.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
IW_JS = V2 / "intel_workbench.js"
FV_JS = V2 / "frontier_viz.js"
WR_JS = V2 / "war_room_viz.js"
JS_FILES = (IW_JS, FV_JS, WR_JS)

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="Node.js is required for JS VM verification")

HOSTILE = (
    '<script>alert("xss1")</script>',
    '<img src=x onerror=alert("xss2")>',
    '" onclick="alert(3)" data-evil="',
    "</section><svg onload=alert(6)>",
)

# Distinct, stable root markers emitted by each home-deck section.
M_BANNER = "data-v21-16-pre-account-banner"
M_SYSMAP = "data-v21-14-system-map"
M_PAPER = "data-v21-14-paper-health"
M_PULSE = "data-fos-pulse-snapshot"
M_STRIP = "data-fos-signal-strip"
M_ZEROCAP = "data-v21-15-zero-cap-rollout"
M_VENUES14 = "data-v21-16-multi-venue-connector"
M_CHERRY_KPI = "data-v21-15-cherry-kpi"
M_CHERRY_CHART = "data-v21-15-cherry-pick-chart"
M_LEDGER = "data-v21-15-perf-ledger"
M_RESURRECT = "data-v21-15-resurrection-lab"
M_ORGANIZER = "data-v21-14-strategy-organizer"
M_DESKS = "data-master-desks-board"
M_LIVETRACK = "data-live-tracking-panel"
M_PILLARS = "data-v21-15-pillars-gap"
M_HOMECMD = "data-v21-13-home-command"
M_MATRIX = "data-v21-13-live-money-matrix"
M_NEXT = "data-v21-14-next-actions"

HARNESS_PRELUDE = r"""
const fs = require("fs");
const vm = require("vm");
const [iwPath, fvPath, wrPath] = process.argv.slice(1, 4);
function load(path, name) {
  const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, WeakMap, Map, Set, RegExp, parseFloat, parseInt, isFinite, isNaN };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInNewContext(fs.readFileSync(path, "utf8"), ctx);
  return ctx[name];
}
const IW = load(iwPath, "ApexIntelWorkbench");
const AF = load(fvPath, "ApexFrontier");
const WR = load(wrPath, "ApexWarRoom");
const payload = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
const count = (html, needle) => html.split(needle).length - 1;
"""


def _run(body: str, payload: Any = None) -> dict[str, Any]:
    if NODE is None:
        pytest.skip("Node.js is required for JS VM verification")
    script = HARNESS_PRELUDE + body
    res = subprocess.run(
        [NODE, "-e", script, str(IW_JS), str(FV_JS), str(WR_JS)],
        input=json.dumps(payload if payload is not None else {}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        for k, v in attrs:
            self.attrs.append((tag.lower(), k.lower(), v))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def _assert_markup_is_safe(html: str) -> _Parser:
    p = _Parser()
    p.feed(html)
    p.close()
    assert not {"script", "img", "iframe", "object", "embed", "link", "style"} & set(p.tags)
    for tag, name, val in p.attrs:
        assert not name.startswith("on"), f"inline handler {name} on <{tag}>"
        assert name != "data-act", f"data-act control on <{tag}>"
        if val is not None:
            low = val.strip().lower()
            assert "javascript:" not in low
            assert "http://" not in low and "https://" not in low
    return p


# ------------------------------------------------------------------------------------------ fixtures
def _pillars_and_resurrection_payload() -> dict[str, Any]:
    pillars = [
        {
            "pillar_id": f"P{i:02d}",
            "name": f"Pillar {i}",
            "coverage_status": "FULLY_COVERED" if i <= 10 else "PARTIAL_COVERAGE",
            "maturity_score_0_100": 80,
            "engines_built_count": 3,
            "engines_expected_count": 4,
            "what_is_covered": "covered text",
            "what_is_missed_or_blocking": "missing text",
        }
        for i in range(1, 17)
    ]
    rows = [
        {
            "strategy_id": f"s{i:02d}",
            "display_name": f"Retired {i}",
            "cohort": "OLD_LEGACY",
            "evaluation_role": "CORE_ENGINE",
            "verdict": "STILL_FAILED_CONFIRMED" if i > 3 else "RESURRECTED_PASS",
            "original_failure_reason": "decayed",
            "before_oos_sharpe": 0.1,
            "after_oos_sharpe": 0.5,
            "before_max_dd_pct": 30,
            "after_max_dd_pct": 20,
            "sharpe_delta_oos": 0.4,
            "cost_savings_bps_yr": 10,
            "plain_english_diagnosis": "ok",
        }
        for i in range(1, 24)
    ]
    return {
        "estate_verticals_gap_audit": {
            "available": True,
            "data_origin": "local_verified",
            "hard_lines_1_5_clean": True,
            "summary": {"overall_estate_coverage_pct": 70, "pillar_average_maturity_pct": 80, "total_engines_verified": 40},
            "pillars": pillars,
            "data_lake": {"domain_count": 2, "domains_present_count": 2, "domains": [
                {"dataset_key": "data/a", "utilization_status": "ACTIVELY_EXPLOITED"},
                {"dataset_key": "data/b", "utilization_status": "UNDER_EXPLOITED_ON_DISK"},
            ]},
            "missed_frontiers": [{"frontier_id": "F01", "title": "Frontier one", "priority_rank": 1, "coverage_status": "MISSED"}],
        },
        "retired_resurrection_lab": {
            "available": True,
            "data_origin": "local_verified",
            "summary": {"resurrected_pass_count": 3, "promising_borderline_count": 0, "still_failed_confirmed_count": 20},
            "cohorts": {},
            "results": rows,
            "causality_proof": {"all_ok": True},
        },
    }


def _alert_fixture() -> dict[str, Any]:
    """intel_workbench with a live vertical, a stale vertical, a simulated stress vertical and hostile row text."""
    def card(status: str, age_s: float, **extra: Any) -> dict[str, Any]:
        base = {"status": status, "present": True, "available": True, "age_s": age_s, "source": "state/x.json"}
        base.update(extra)
        return base

    return {
        "intel_workbench": {
            "overall_status": "CRIT",
            "present_count": 3,
            "total_verticals": 23,
            "vol": card("WARN", 20.0, regime="NEGATIVE_GAMMA_ACCEL"),
            "oev": card("CRIT", 4000.0),                       # stale vertical (> 900 s)
            "risk": card("CRIT", 30.0, is_simulated=True, risk_grade="D", crises_total=7, survived_crises_count=2),
            "screener": [
                {"category": "GEX", "severity": "CRIT", "subject": "LIVEETH", "metric_bp": 120.0, "metric_label": "+120 bp", "detail": "live gamma flip", "card": "vol"},
                {"category": "CRISIS", "severity": "CRIT", "subject": "FTX-STRESS", "metric_bp": 1500.0, "metric_label": "-15% DD", "detail": "liquidated", "card": "risk", "is_simulated": True},
                {"category": "CRISIS", "severity": "CRIT", "subject": "LUNA-STRESS", "metric_bp": 1400.0, "metric_label": "-14% DD", "detail": "liquidated", "card": "risk"},
                {"category": "OEV", "severity": "WARN", "subject": "STALEBTC", "metric_bp": 60.0, "metric_label": "+60 bp", "detail": "old oracle read", "card": "oev"},
                {"category": "TCA", "severity": "CRIT", "subject": HOSTILE[0], "metric_bp": 90.0, "metric_label": HOSTILE[1], "detail": HOSTILE[2], "card": "", "data_origin": "offline_sample"},
            ],
        }
    }


def _risk_glance_fixture() -> dict[str, Any]:
    gates = [{"id": f"gate_{i}", "category": "Ops", "title": f"Gate {i}", "status": "PASS", "plain_english": "ok", "remediation": ""} for i in range(1, 9)]
    gates.append({"id": "kill_switch_infrastructure", "category": "Risk", "title": "Kill switch", "status": "PASS", "plain_english": "ok", "remediation": ""})
    gates.append({"id": "owner_signoff_gate", "category": "Gov", "title": "Owner", "status": "PASS", "plain_english": "ok", "remediation": ""})
    return {
        "go_live": {"gates": gates, "verdict": "READY_FOR_OWNER_SIGNOFF", "readiness_score_pct": 90},
        "council": {"providers": [], "outcome": "UNANIMOUS_PASS", "veto_count": 0, "veto_triggered": False, "consensus_score_pct": 100},
        "council_veto": {"providers": [], "outcome": "VETO_REJECT", "veto_count": 2, "veto_triggered": True},
        "proofs": [
            {"scenario": "FTX Nov 2022", "survived": True, "portfolio_drawdown_pct": 8.2},
            {"scenario": "LUNA May 2022", "survived": True},
            {"scenario": "COVID Mar 2020", "survived": False},
            {"scenario": HOSTILE[0], "survived": True},
        ],
        "alerts": [
            {"title": "real depeg", "severity": "CRIT"},
            {"title": "old read", "is_stale": True},
            {"title": "stale by age", "age_s": 901},
            {"title": "boundary is live", "age_s": 900},
            {"title": "stress fixture", "is_simulated": True},
            {"title": "sample origin", "data_origin": "offline_sample"},
        ],
    }


# ------------------------------------------------------------------------------------------ 1. syntax + CSP
@needs_node
@pytest.mark.parametrize("path", JS_FILES, ids=lambda p: p.name)
def test_node_check_and_static_csp_invariants(path: Path):
    res = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stderr

    text = path.read_text(encoding="utf-8")
    # Header comments legitimately *name* the banned constructs ("ZERO eval / document.write ..."); judge code only.
    code = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    code = re.sub(r"(?m)^\s*//.*$", "", code)
    assert "eval(" not in code
    assert "new Function" not in code
    assert "document.write" not in code
    assert "javascript:" not in code.lower()
    assert "onclick=" not in code.lower()
    assert "http://" not in text and "https://" not in text
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text), "external host reference"


def test_version_strings_untouched_by_this_wave():
    # Wave 47's max-profit turn-on order owns the current lockstep version bump (v23.1.0); Wave 39-E itself moved no version string.
    assert 'const VERSION = "23.1.0";' in IW_JS.read_text(encoding="utf-8")
    assert 'version: "23.1.0"' in FV_JS.read_text(encoding="utf-8")


# ------------------------------------------------------------------------------------------ 2. home-deck lenses
@needs_node
def test_home_lenses_export_and_default_all_is_byte_identical():
    out = _run(
        r"""
const a = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false });
const b = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false, homeLens: "all" });
const c = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false, lens: "all" });
const bogus = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false, homeLens: "does-not-exist" });
const aliasPulse = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false, lens: "pulse" });
const pulse = IW.renderHomeUpgradeDeckHtml(payload, { viewer: false, homeLens: "pulse" });
const noOpts = IW.renderHomeUpgradeDeckHtml(payload);
process.stdout.write(JSON.stringify({
  lenses: IW.HOME_LENSES, meta: Object.keys(IW.HOME_LENS_META), frozen: Object.isFrozen(IW.HOME_LENSES),
  same_ab: a === b, same_ac: a === c, same_bogus: a === bogus, same_alias: aliasPulse === pulse,
  noOptsLens: (noOpts.match(/data-fos-active-lens="([^"]*)"/) || [])[1],
  prefix: a.slice(0, 120), drawers: count(a, "fos-deep-drawer"),
}));
""",
        {},
    )
    assert out["lenses"] == ["pulse", "golive", "alpha", "desks", "all"]
    assert out["meta"] == ["pulse", "golive", "alpha", "desks", "all"]
    assert out["frozen"] is True
    assert out["same_ab"] and out["same_ac"] and out["same_bogus"]
    assert out["same_alias"], "`opts.lens` must alias `opts.homeLens`"
    assert out["noOptsLens"] == "all"
    assert out["prefix"].startswith('<div class="hnc-deck" data-v21-13-home-deck="1" data-fos-active-lens="all">')
    assert out["drawers"] == 0, "legacy full output must not gain drawers unless compact is requested"


@needs_node
def test_each_lens_renders_a_distinct_focused_slice_with_stamped_attribute():
    payload = _pillars_and_resurrection_payload()
    out = _run(
        r"""
const res = {};
for (const lens of ["pulse", "golive", "alpha", "desks", "all"]) {
  const html = IW.renderHomeUpgradeDeckHtml(payload, { homeLens: lens, viewer: false });
  const viewerHtml = IW.renderHomeUpgradeDeckHtml(payload, { homeLens: lens, viewer: true, hideBalance: true });
  res[lens] = {
    html, viewerHtml,
    stamp: (html.match(/data-fos-active-lens="([^"]*)"/) || [])[1],
    len: html.length,
  };
}
process.stdout.write(JSON.stringify(res));
""",
        payload,
    )
    html = {k: v["html"] for k, v in out.items()}
    for lens, v in out.items():
        assert v["stamp"] == lens
        assert f'data-fos-active-lens="{lens}"' in v["html"]
        assert "NaN" not in v["html"] and "undefined" not in v["html"], lens
        assert "data-act=" not in v["viewerHtml"], f"viewer lens {lens} must carry zero data-act controls"
        _assert_markup_is_safe(v["html"])
        _assert_markup_is_safe(v["viewerHtml"])
        assert (f'data-fos-lens-caption="{lens}"' in v["html"]) == (lens != "all")

    # Executive Pulse: crisp, zero wall-of-cards.
    pulse = html["pulse"]
    for marker in (M_BANNER, M_SYSMAP, M_PAPER, M_PULSE, M_STRIP):
        assert marker in pulse, marker
    for marker in (M_PILLARS, M_RESURRECT, M_LEDGER, M_ORGANIZER, M_MATRIX, M_HOMECMD, M_ZEROCAP, M_VENUES14, M_DESKS):
        assert marker not in pulse, f"pulse must not dump {marker}"
    assert out["pulse"]["len"] < out["all"]["len"] / 2

    # Go-Live & 14 Venues
    golive = html["golive"]
    for marker in (M_BANNER, M_ZEROCAP, M_VENUES14):
        assert marker in golive, marker
    assert golive.count('data-v21-16-s1-eng="1"') == 7 or golive.count('data-v21-16-s1-eng="1"') == 0
    for marker in (M_CHERRY_KPI, M_LEDGER, M_PILLARS, M_RESURRECT, M_SYSMAP, M_DESKS, M_LIVETRACK):
        assert marker not in golive, f"golive must not dump {marker}"

    # Alpha & Performance
    alpha = html["alpha"]
    for marker in (M_CHERRY_KPI, M_CHERRY_CHART, M_LEDGER, M_RESURRECT, M_ORGANIZER):
        assert marker in alpha, marker
    for marker in (M_BANNER, M_PILLARS, M_DESKS, M_LIVETRACK, M_SYSMAP, M_ZEROCAP):
        assert marker not in alpha, f"alpha must not dump {marker}"

    # Neural & 10 Desks
    desks = html["desks"]
    for marker in (M_DESKS, M_LIVETRACK, M_PILLARS, 'data-lt-couplings="1"'):
        assert marker in desks, marker
    assert 'data-lt-active-tab="couplings"' in desks
    for marker in (M_LEDGER, M_RESURRECT, M_ORGANIZER, M_BANNER, M_SYSMAP, M_CHERRY_KPI):
        assert marker not in desks, f"desks must not dump {marker}"

    # Full legacy deck still has every legacy section and none of the focused-only ones.
    full = html["all"]
    for marker in (M_BANNER, M_SYSMAP, M_NEXT, M_ZEROCAP, M_CHERRY_KPI, M_HOMECMD, M_MATRIX, M_LIVETRACK):
        assert marker in full, marker
    assert M_PULSE not in full and M_STRIP not in full


@needs_node
def test_desks_lens_honours_an_explicit_live_tracking_tab():
    out = _run(
        r"""
process.stdout.write(JSON.stringify({
  omitted: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "desks" }),
  allTab: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "desks", ltTab: "all" }),
  fleet: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "desks", ltTab: "fleet" }),
}));
""",
        {},
    )
    assert 'data-lt-active-tab="couplings"' in out["omitted"]
    assert 'data-lt-active-tab="all"' in out["allTab"]
    assert 'data-lt-active-tab="fleet"' in out["fleet"]


# ------------------------------------------------------------------------------------------ 3. deep drawers
@needs_node
def test_compact_deep_drawers_with_crisp_count_summaries():
    payload = _pillars_and_resurrection_payload()
    out = _run(
        r"""
process.stdout.write(JSON.stringify({
  desks: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "desks" }),
  alpha: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "alpha" }),
  alphaOpenAll: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "alpha", openDrawers: true }),
  alphaOpenOne: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "alpha", openDrawers: ["resurrection-table"] }),
  alphaFiltered: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "alpha", perfSearch: "carry", stratSearch: "trend" }),
  alphaFull: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "alpha", compact: false }),
  allCompact: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "all", compact: true, isNeuralRoute: true }),
  allNeural: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "all", isNeuralRoute: true }),
  pillarsLegacy: IW.renderPillarsGapMapHtml(payload, {}),
  pillarsCompact: IW.renderPillarsGapMapHtml(payload, { compact: true }),
  drawerExport: IW.renderDeepDrawerHtml("k<>", "Show <b>all</b> 5", "<p>inner</p>", { open: true }),
  drawerClosed: IW.renderDeepDrawerHtml("k", "s", "<p>x</p>"),
}));
""",
        payload,
    )

    desks = out["desks"]
    assert '<details class="fos-deep-drawer" data-fos-drawer="pillars">' in desks, "closed by default"
    assert "Show all 16 pillars · 10 fully covered · 6 partial coverage" in desks
    assert 'data-fos-drawer="datalake-domains"' in desks and 'data-fos-drawer="missed-frontiers"' in desks
    assert "Show the 1 ranked missed legal frontiers" in desks
    # Full technical depth is still in the DOM, one click away.
    assert 'data-v21-15-pillar-card="P16"' in desks

    alpha = out["alpha"]
    assert 'data-fos-drawer="resurrection-table"' in alpha
    assert "Show all 23 strategies · 3 pass · 0 borderline · 20 still failed" in alpha
    assert 'data-fos-drawer="perf-ledger"' in alpha and 'data-fos-drawer="perf-verticals"' in alpha
    assert 'data-fos-drawer="organizer"' in alpha
    assert 'data-rrl-id="s23"' in alpha
    assert "<details class=\"fos-deep-drawer\" data-fos-drawer=\"resurrection-table\">" in alpha
    assert alpha.count("<details") == alpha.count("</details>")

    assert out["alphaOpenAll"].count('class="fos-deep-drawer" data-fos-drawer="') == out["alphaOpenAll"].count('" open>')
    assert 'data-fos-drawer="resurrection-table" open>' in out["alphaOpenOne"]
    assert 'data-fos-drawer="perf-ledger" open>' not in out["alphaOpenOne"]
    # Active filters auto-open the drawers that hide them.
    assert 'data-fos-drawer="perf-ledger" open>' in out["alphaFiltered"]
    assert 'data-fos-drawer="organizer" open>' in out["alphaFiltered"]
    assert "fos-deep-drawer" not in out["alphaFull"], "compact:false restores flat panels"

    # Legacy `all` is unchanged unless compact is requested.
    assert "fos-deep-drawer" not in out["allNeural"]
    assert "fos-deep-drawer" not in out["pillarsLegacy"]
    assert 'data-fos-drawer="pillars"' in out["allCompact"]
    assert 'data-fos-drawer="pillars"' in out["pillarsCompact"]

    # Drawer helper escapes the key and summary.
    assert 'data-fos-drawer="k&lt;&gt;" open>' in out["drawerExport"]
    assert "Show &lt;b&gt;all&lt;/b&gt; 5" in out["drawerExport"]
    assert "<p>inner</p>" in out["drawerExport"]
    assert " open" not in out["drawerClosed"].split(">")[0]
    for key in ("desks", "alpha", "alphaOpenAll", "allCompact", "pillarsCompact", "drawerExport"):
        _assert_markup_is_safe(out[key])


# ------------------------------------------------------------------------------------------ 4. alert hygiene
@needs_node
def test_classify_card_alert_state_precedence_and_thresholds():
    out = _run(
        r"""
const c = IW.classifyCardAlertState;
process.stdout.write(JSON.stringify({
  live: c({ status: "OK", age_s: 5 }),
  nullCard: c(null),
  boundary: c({ age_s: 900 }),
  justOver: c({ age_s: 901 }),
  flagStale: c({ is_stale: true }),
  sim: c({ is_simulated: true }),
  simOrigin: c({ data_origin: "offline_sample" }),
  simBeatsStale: c({ is_simulated: true, is_stale: true, age_s: 99999 }),
  originCase: c({ data_origin: " OFFLINE_SAMPLE " }),
  notSimOrigin: c({ data_origin: "live_public" }),
  custom: c({ age_s: 100 }, { staleAfterS: 50 }),
  serverSaysFresh: c({ is_stale: false, age_s: 5000 }),
  serverSaysStale: c({ is_stale: true, age_s: 5 }),
  stringFlagIgnored: c({ is_stale: "false", age_s: 5000 }),
  hours: c({ age_s: 4000 }),
  days: c({ age_s: 3 * 86400 }),
  limit: IW.STALE_AFTER_S,
}));
""",
        {},
    )
    assert out["limit"] == 900
    assert out["live"]["state"] == "live" and out["live"]["label"] == "LIVE"
    assert out["nullCard"]["state"] == "live"
    assert out["boundary"]["state"] == "live"
    assert out["justOver"]["state"] == "stale"
    assert out["flagStale"]["state"] == "stale" and out["flagStale"]["label"] == "STALE"
    assert out["sim"]["state"] == "simulated" and out["sim"]["label"] == "SIMULATED STRESS"
    assert out["simOrigin"]["state"] == "simulated"
    assert out["originCase"]["state"] == "simulated"
    assert out["notSimOrigin"]["state"] == "live"
    assert out["simBeatsStale"]["state"] == "simulated" and out["simBeatsStale"]["stale"] is True
    assert out["custom"]["state"] == "stale"
    # Wave 39-A tags every feed with its own TTL-aware verdict; an explicit boolean beats the generic 900 s age rule.
    assert out["serverSaysFresh"]["state"] == "live"
    assert out["serverSaysStale"]["state"] == "stale" and out["serverSaysStale"]["label"] == "STALE · 5s"
    assert out["stringFlagIgnored"]["state"] == "stale", "non-boolean flags fall back to the age rule"
    assert out["hours"]["label"] == "STALE · 1.1h"
    assert out["days"]["label"] == "STALE · 3.0d"


@needs_node
def test_simulated_stress_rows_and_cards_never_render_as_live_crit_alarms():
    out = _run(
        r"""
const html = IW.renderWorkbenchHtml(payload, { isViewer: false });
const hidden = IW.renderWorkbenchHtml(payload, { isViewer: false, hideSimulated: true });
const rows = IW.buildScreenerRows(payload.intel_workbench, null);
const tbody = (h) => (h.match(/<tbody>[\s\S]*?<\/tbody>/g) || []).join("");
const rowFor = (h, subj) => (h.match(new RegExp("<tr[^>]*>(?:(?!</tr>)[\\s\\S])*" + subj + "(?:(?!</tr>)[\\s\\S])*</tr>")) || [""])[0];
const cardHead = (h, key) => { const i = h.indexOf('data-intel-card="' + key + '"'); return i < 0 ? "" : h.slice(i, i + 700); };
process.stdout.write(JSON.stringify({
  html, hidden,
  order: rows.map(r => r.subject + ":" + r.alert_state),
  via: rows.map(r => r.subject + ":" + r.alert_via),
  live: rowFor(html, "LIVEETH"), ftx: rowFor(html, "FTX-STRESS"), luna: rowFor(html, "LUNA-STRESS"),
  stale: rowFor(html, "STALEBTC"), riskHead: cardHead(html, "risk"), oevHead: cardHead(html, "oev"), volHead: cardHead(html, "vol"),
  hiddenRiskCard: hidden.indexOf('data-intel-card="risk"'), shownRiskCard: html.indexOf('data-intel-card="risk"'),
  filterAll: IW.filterScreenerRows(rows, "ALL").length,
  filterHide: IW.filterScreenerRows(rows, "ALL", { hideSimulated: true }).length,
  filterHideCrisis: IW.filterScreenerRows(rows, "CRISIS", { hideSimulated: true }).length,
  screenerHide: IW.renderScreenerHtml(rows, "ALL", { hideSimulated: true }),
  screenerShow: IW.renderScreenerHtml(rows, "ALL"),
}));
""",
        _alert_fixture(),
    )

    # Live rows lead; stale next; simulated last, so the screener opens on real signals.
    assert out["order"][0] == "LIVEETH:live"
    assert out["order"][1] == "STALEBTC:stale"
    assert {o for o in out["order"][2:]} == {"FTX-STRESS:simulated", "LUNA-STRESS:simulated", f"{HOSTILE[0]}:simulated"}
    # Provenance: a row under a simulated vertical is attributed to that vertical (even when also self-flagged);
    # a self-flagged row with no vertical is attributed to itself.
    assert "FTX-STRESS:parent" in out["via"] and "LUNA-STRESS:parent" in out["via"] and f"{HOSTILE[0]}:self" in out["via"]
    assert "LIVEETH:" in out["via"] and "STALEBTC:" in out["via"]

    # The live row keeps its honest operational alarm.
    assert '<span class="pill bad">CRIT</span>' in out["live"]
    assert "data-iw-alert-state" not in out["live"]

    # Simulated stress rows (flagged on the row OR inherited from a simulated vertical) are calm, never CRIT.
    for key in ("ftx", "luna"):
        assert "SIMULATED STRESS" in out[key]
        assert 'data-iw-alert-state="simulated"' in out[key]
        assert "pill bad" not in out[key] and ">CRIT<" not in out[key]
        assert '<span class="pill info"' in out[key]
        assert 'title="Last reported status: CRIT"' in out[key]

    # Stale feeds say how stale instead of mixing with live trading faults.
    assert "STALE · 1.1h" in out["stale"]
    assert 'data-iw-alert-state="stale"' in out["stale"]
    assert "pill warn" not in out["stale"]

    # Cards: simulated and stale verticals demote their status pill; live cards are untouched.
    assert "SIMULATED STRESS" in out["riskHead"] and 'data-iw-alert-state="simulated"' in out["riskHead"]
    assert 'pill bad">CRIT' not in out["riskHead"]
    assert "STALE · 1.1h" in out["oevHead"] and 'pill bad">CRIT' not in out["oevHead"]
    assert 'pill warn">WARN' in out["volHead"] and "data-iw-alert-state" not in out["volHead"]

    # SHOWN pill is only "bad" for a LIVE CRIT row.
    assert "iw-screener-title" in out["html"]

    # hideSimulated filters simulated rows and vertical cards out of the live view and reports how many were hidden.
    assert out["filterAll"] == 5 and out["filterHide"] == 2 and out["filterHideCrisis"] == 0
    hidden = out["hidden"]
    assert "FTX-STRESS" not in hidden and "LUNA-STRESS" not in hidden
    assert out["hiddenRiskCard"] == -1 and out["shownRiskCard"] > 0
    assert 'data-iw-hidden-simulated="3"' in out["screenerHide"]
    assert "3 simulated stress rows hidden" in out["screenerHide"]
    assert "data-iw-hidden-simulated" not in out["screenerShow"]

    # Hostile text is escaped everywhere, including the simulated-origin row.
    for key in ("html", "hidden", "screenerShow"):
        assert "<script>" not in out[key] and "<img src=x" not in out[key]
        _assert_markup_is_safe(out[key])
    assert "&lt;script&gt;" in out["html"]


@needs_node
def test_legacy_live_rows_render_exactly_as_before():
    """A payload with only live, fresh rows must keep the legacy markup (no alert-state attributes, same tone)."""
    live = {
        "intel_workbench": {
            "overall_status": "OK", "present_count": 1, "total_verticals": 23,
            "vol": {"status": "WARN", "present": True, "available": True, "age_s": 12.0, "source": "state/vol.json"},
            "screener": [
                {"category": "GEX", "severity": "CRIT", "subject": "BTC", "metric_bp": 10, "metric_label": "x", "detail": "d", "card": "vol"},
                {"category": "GEX", "severity": "WARN", "subject": "ETH", "metric_bp": 5, "metric_label": "y", "detail": "d", "card": "vol"},
            ],
        }
    }
    out = _run(
        r"""
const html = IW.renderWorkbenchHtml(payload, {});
process.stdout.write(JSON.stringify({ html, shown: IW.renderScreenerHtml(IW.buildScreenerRows(payload.intel_workbench, null), "ALL") }));
""",
        live,
    )
    assert "data-iw-alert-state" not in out["html"]
    assert "SIMULATED STRESS" not in out["html"] and "STALE" not in out["html"]
    assert out["html"].count('<span class="pill bad">CRIT</span>') == 1
    assert '<span class="pill bad">2 SHOWN</span>' in out["shown"]


@needs_node
def test_live_signal_summary_strip_counts_and_calm_markup():
    out = _run(
        r"""
const strip = IW.renderLiveSignalSummaryStripHtml(payload, {});
const viaIw = IW.renderLiveSignalSummaryStripHtml(payload.intel_workbench, {});
const empty = IW.renderLiveSignalSummaryStripHtml({}, {});
const nul = IW.renderLiveSignalSummaryStripHtml(null);
process.stdout.write(JSON.stringify({ strip, viaIw, empty, nul }));
""",
        _alert_fixture(),
    )
    strip = out["strip"]
    assert out["viaIw"] == strip, "accepts either the full payload or the intel_workbench object"
    assert 'data-fos-signal-strip="1"' in strip and 'role="status"' in strip
    # 1 live actionable row (LIVEETH); 1 stale feed (oev, deduped with its stale row);
    # simulated fixtures = the risk vertical + the one self-flagged non-vertical row.
    assert 'data-fos-signal-chip="live" data-count="1"' in strip and "1 Live Actionable" in strip
    assert 'data-fos-signal-chip="stale" data-count="1"' in strip and "1 Stale Feeds" in strip
    assert 'data-fos-signal-chip="simulated" data-count="2"' in strip and "2 Simulated Stress Fixtures" in strip
    assert "never count as live faults" in strip
    assert "pill bad" not in strip, "the calm strip never uses the crimson alarm tone"
    assert "data-act=" not in strip
    for key in ("empty", "nul"):
        assert 'data-fos-signal-chip="live" data-count="0"' in out[key]
        assert "NaN" not in out[key] and "undefined" not in out[key]
    _assert_markup_is_safe(strip)


@needs_node
def test_pulse_lens_includes_the_signal_strip_and_workbench_shows_it_too():
    out = _run(
        r"""
process.stdout.write(JSON.stringify({
  pulse: IW.renderHomeUpgradeDeckHtml(payload, { homeLens: "pulse" }),
  workbench: IW.renderWorkbenchHtml(payload, {}),
}));
""",
        _alert_fixture(),
    )
    assert 'data-fos-signal-chip="stale" data-count="1"' in out["pulse"]
    assert 'data-fos-signal-strip="1"' in out["workbench"]


# ------------------------------------------------------------------------------------------ 5. war room strip
@needs_node
def test_risk_classifier_and_glance_strip_separate_live_alerts_from_simulated_stress():
    fx = _risk_glance_fixture()
    out = _run(
        r"""
const c = WR.classifyRiskSignal;
const mk = (extra) => Object.assign({
  goLive: payload.go_live, aiCouncil: payload.council, crisisProofs: payload.proofs, liveAlerts: payload.alerts,
}, extra || {});
process.stdout.write(JSON.stringify({
  cls: {
    live: c({}).state, nul: c(null).state, boundary: c({ age_s: 900 }).state, over: c({ age_s: 901 }).state,
    stale: c({ is_stale: true }).state, sim: c({ is_simulated: true }).state, origin: c({ data_origin: "offline_sample" }).state,
    kind: c({ kind: "stress_test" }).state, simBeatsStale: c({ is_simulated: true, is_stale: true }).state,
    serverFresh: c({ is_stale: false, age_s: 5000 }).state, serverStaleLegacy: c({ stale: true, age_s: 1 }).state,
    serverFreshLegacy: c({ stale: false, age_s: 5000 }).state,
  },
  safe: WR.renderRiskExecutiveGlanceStrip(mk({ mainnet: { armed: false } })),
  flatten: WR.renderRiskExecutiveGlanceStrip(mk({ mainnet: { armed: true, flatten: true } })),
  halt: WR.renderRiskExecutiveGlanceStrip(mk({ mainnet: { armed: true, halt: true } })),
  armedLive: WR.renderRiskExecutiveGlanceStrip(mk({ mainnet: { armed: true } })),
  armedQuiet: WR.renderRiskExecutiveGlanceStrip(mk({ mainnet: { armed: true }, liveAlerts: [] })),
  veto: WR.renderRiskExecutiveGlanceStrip(mk({ aiCouncil: payload.council_veto, mainnet: { armed: false } })),
  gatesOnly: WR.renderRiskExecutiveGlanceStrip({ goLive: payload.go_live }),
  empty: WR.renderRiskExecutiveGlanceStrip({}),
  nul: WR.renderRiskExecutiveGlanceStrip(null, null),
  armedBool: WR.renderRiskExecutiveGlanceStrip({ mainnetArmed: false }),
}));
""",
        fx,
    )
    cls = out["cls"]
    assert cls == {
        "live": "live", "nul": "live", "boundary": "live", "over": "stale", "stale": "stale",
        "sim": "simulated", "origin": "simulated", "kind": "simulated", "simBeatsStale": "simulated",
        "serverFresh": "live", "serverStaleLegacy": "stale", "serverFreshLegacy": "live",
    }

    safe = out["safe"]
    assert 'data-war-room="risk-glance-strip"' in safe
    assert 'data-wr-glance-posture="SAFE_LOCK"' in safe
    # Live: the real depeg and the alert exactly at the 900 s boundary. Stale: "old read" and "stale by age" (901 s).
    # Simulated: the 2 simulated alerts + the 4 stress-test proofs.
    assert 'data-wr-live-alerts="2"' in safe and 'data-wr-stale-feeds="2"' in safe and 'data-wr-sim-proofs="6"' in safe
    assert "2 LIVE ALERTS" in safe and "2 stale feeds shown separately" in safe
    assert "MAINNET DISARMED" in safe and "no live orders can be placed" in safe
    assert "0 ACTIVE VETOES" in safe and "no order authority" in safe
    assert "Kill-switch gate: PASS" in safe and "HALT and FLATTEN are never blocked" in safe
    # Historical / simulated stress proofs are visibly separate and never alarm-toned.
    assert "Historical / simulated stress proofs" in safe
    assert "FTX Nov 2022 · SURVIVED · SIMULATED" in safe
    assert "COVID Mar 2020 · LIQUIDATED IN REPLAY · SIMULATED" in safe
    assert "3/4 scenarios survived" in safe and "FTX, Luna and COVID" in safe
    chips = re.findall(r'<span class="pill ([a-z]*)" data-war-room="stress-proof-chip">', safe)
    assert chips and set(chips) <= {"info", "warn"}, "stress proofs must never use the bad/crimson tone"

    assert 'data-wr-glance-posture="FLATTEN"' in out["flatten"] and "FLATTEN ACTIVE" in out["flatten"]
    assert 'data-wr-glance-posture="HALT"' in out["halt"] and "HALT ACTIVE" in out["halt"]
    assert 'data-wr-glance-posture="ACTION"' in out["armedLive"] and "ACTION NEEDED" in out["armedLive"]
    assert 'data-wr-glance-posture="WATCH"' in out["armedQuiet"] and "MAINNET ARMED" in out["armedQuiet"]
    assert "1 VETO" not in out["veto"] and "2 VETOES" in out["veto"] and 'data-wr-active-vetoes="2"' in out["veto"]
    assert 'data-glance-cell="vetoes" data-glance-tone="bad"' in out["veto"]
    assert 'data-wr-glance-posture="GATES_ONLY"' in out["gatesOnly"] and "ARM STATE NOT REPORTED" in out["gatesOnly"]
    assert 'data-wr-glance-posture="SAFE_LOCK"' in out["armedBool"]

    for key in ("empty", "nul"):
        assert 'data-wr-glance-posture="UNKNOWN"' in out[key]
        assert "NOT REPORTED" in out[key] and "No stress-test proofs reported" in out[key]
        assert "NaN" not in out[key] and "undefined" not in out[key]

    for key in ("safe", "flatten", "halt", "armedLive", "veto", "gatesOnly", "empty", "nul"):
        _assert_markup_is_safe(out[key])


@needs_node
def test_glance_strip_is_embedded_at_the_top_of_both_war_room_renderers_and_stays_opt_out():
    fx = _risk_glance_fixture()
    out = _run(
        r"""
const o = { theme: "obsidian-acid", mainnet: { armed: false }, crisisProofs: payload.proofs, liveAlerts: payload.alerts, goLive: payload.go_live, aiCouncil: payload.council };
process.stdout.write(JSON.stringify({
  gl: WR.renderGoLiveMissionControl(payload.go_live, o),
  glOff: WR.renderGoLiveMissionControl(payload.go_live, { theme: "obsidian-acid", glance: false }),
  glPlain: WR.renderGoLiveMissionControl(payload.go_live, { theme: "obsidian-acid" }),
  council: WR.renderAiCouncilRoom(payload.council, o),
  councilOff: WR.renderAiCouncilRoom(payload.council, { glance: false }),
  councilEmpty: WR.renderAiCouncilRoom({}, {}),
  exports: Object.keys(WR).sort(),
}));
""",
        fx,
    )
    gl, council = out["gl"], out["council"]
    assert gl.index('data-war-room="risk-glance-strip"') < gl.index("<header")
    assert council.index('data-war-room="risk-glance-strip"') < council.index('<header class="wow-card-head">')
    # Pre-existing hooks keep working next to the strip.
    assert gl.count('data-war-room="gate-tile"') == 10 and 'data-owner-signoff-lock="true"' in gl
    assert "GO-LIVE 10-GATE MISSION CONTROL" in gl and "OWNER SIGN-OFF LOCK ACTIVE" in gl
    assert 'data-advisory-lock="true"' in council and 'data-war-room="veto-shield"' in council
    assert "VETO SHIELD ARMED" in council

    assert "risk-glance-strip" not in out["glOff"] and "risk-glance-strip" not in out["councilOff"]
    # The go-live renderer alone can only read gates; it never invents a council result or arm state.
    assert "NOT REPORTED" in out["glPlain"] and 'data-wr-glance-posture="GATES_ONLY"' in out["glPlain"]
    # An empty council record claims no verdict.
    assert "Council result not reported to this view" in out["councilEmpty"] or "NOT REPORTED" in out["councilEmpty"]

    for export in (
        "renderPnlWaterfall", "renderLiquidationMagnetBar", "renderAiCouncilRoom", "renderGoLiveMissionControl",
        "resolveTheme", "normalizeWaterfall", "normalizeClusters", "escapeHtml", "THEME_PRESETS",
        "renderRiskExecutiveGlanceStrip", "classifyRiskSignal",
    ):
        assert export in out["exports"], export
    for key in ("gl", "council", "councilEmpty"):
        _assert_markup_is_safe(out[key])


@needs_node
def test_war_room_glance_escapes_hostile_input_and_cannot_be_tricked_into_a_pass():
    fx = _risk_glance_fixture()
    fx["go_live"]["gates"][0]["status"] = HOSTILE[0]            # garbage status fails closed to BLOCK
    out = _run(
        r"""
const strip = WR.renderRiskExecutiveGlanceStrip({
  goLive: payload.go_live, aiCouncil: payload.council, mainnet: { armed: false },
  crisisProofs: [{ scenario: payload.proofs[3].scenario }, { name: "x".repeat(200) }, { id: 7 }, null, 5],
  liveAlerts: [null, 4, "str", { data_origin: 12 }],
}, { theme: "apex-ember" });
process.stdout.write(JSON.stringify({ strip }));
""",
        fx,
    )
    strip = out["strip"]
    assert "<script>" not in strip and "&lt;script&gt;" in strip
    assert "1 blocked launch gate" in strip, "an unknown gate status fails closed to BLOCK"
    assert "not an emergency" in strip
    assert "x" * 29 not in strip, "scenario names are truncated"
    assert "NaN" not in strip and "undefined" not in strip
    _assert_markup_is_safe(strip)


# ------------------------------------------------------------------------------------------ 6. frontier
def _frontier_fixtures() -> dict[str, Any]:
    gates = [{"gate_number": i, "gate_name": f"gate_{i}", "status": "PASS", "summary": f"ok {i}"} for i in range(1, 9)]
    return {
        "suite12": {
            "available": True, "status": "OK", "crises_survived": 7, "crises_total": 7,
            "profiles": [{"profile": "MAX_PROP_50V", "display_name": "Max", "starting_nav_usd": 200000, "cagr_pct": 144.73,
                          "sharpe": 3.1, "max_dd_pct": 17.5, "avg_enb": 4.2, "all_7_crises_survived": True}],
            "pillars": [{"pillar_id": "P1", "display_name": "Carry " + HOSTILE[1], "margin_layer": "CARRY", "standalone_cagr_pct": 12.3,
                         "standalone_sharpe": 1.5, "standalone_max_dd_pct": 5, "roundtrip_cost_bp": 2.1, "primary_venue": "HL"}],
        },
        "suiteFlash": {
            "available": True,
            "vectors": [{"vector_id": "v1", "label": "V1 " + HOSTILE[0], "chain": "evm", "provider": "aave", "expected_net_profit_usd": 12.3,
                         "flashloan_notional_usd": 1000000, "posted_margin_usd": 0, "annualized_romc_pct": 50, "provider_fee_bp": 5,
                         "allocated": True, "executable": True, "channel": "PRIVATE_BUNDLE"}],
            "safety_verifier": {"gates": gates, "gates_passed": 8, "gates_total": 8, "verdict": "APPROVED_FOR_PRIVATE_SIM",
                                "approved_for_private_sim": True, "adversarial_control_blocked": True, "bundle_id": "b1"},
            "allocator_summary": {"allocated_count": 1, "total_candidates": 1},
        },
        "gm": {"independent_multi_stack": {"benchmark_frontier": {
            "registry_trials": 320,
            "tiers": [{"tier_id": "T1_REAL_PC", "label": "Real-PC " + HOSTILE[1], "mechanism": "m", "cagr_pct": 37.0, "sharpe": 1.2, "max_dd_pct": 10, "provenance_tier": "REAL_PC_LOCAL"}],
            "gap_to_200_300_diagnosis": [{"bottleneck": "Cost drag", "fix": "Maker-only", "target_contribution_pct": 12}, {"bottleneck": "b2", "fix": "f2", "target_contribution_pct": 3}],
        }}},
    }


FRONTIER_HOST = r"""
function makeHost() {
  const h = { innerHTML: "", style: {}, clientWidth: 720, clientHeight: 220, openDrawers: {}, listeners: {},
    addEventListener(ev, fn) { (h.listeners[ev] = h.listeners[ev] || []).push(fn); },
    removeEventListener() {},
    querySelector() { return null; },
    querySelectorAll(sel) {
      if (String(sel).indexOf("details[data-fv-deep-drawer]") >= 0) {
        return Object.keys(h.openDrawers).map(k => ({ getAttribute: () => k, open: h.openDrawers[k] }));
      }
      return [];
    },
  };
  return h;
}
"""


@needs_node
def test_frontier_panels_open_with_provenance_explainer_and_tuck_verbose_dumps_in_drawers():
    out = _run(
        FRONTIER_HOST
        + r"""
const h12 = makeHost();
const c12 = AF.mountTotalSystem12PillarChart(h12, payload.suite12, { selectedProfile: "MAX_PROP_50V", capitalUsd: 200000 });
const first12 = h12.innerHTML;
h12.openDrawers = { pillars: true };            // the viewer opened the drawer
c12.update(payload.suite12);                    // live refresh must not snap it shut
const reopened12 = h12.innerHTML;
const h12off = makeHost();
AF.mountTotalSystem12PillarChart(h12off, { available: false, status: "WARMING" }, {});
const hOpen = makeHost();
AF.mountTotalSystem12PillarChart(hOpen, payload.suite12, { openDrawers: true });

const hf = makeHost();
const cf = AF.mountFlashloanMevPanel(hf, payload.suiteFlash, {});
const firstFlash = hf.innerHTML;
hf.openDrawers = { "safety-gates": true };
cf.update(payload.suiteFlash);
const reopenedFlash = hf.innerHTML;
const hfOff = makeHost();
AF.mountFlashloanMevPanel(hfOff, null, {});

const ha = makeHost();
AF.mountTopographicFrontierCanvas(ha, payload.gm, {});
const alpha = ha.innerHTML;

process.stdout.write(JSON.stringify({
  first12, reopened12, unavailable12: h12off.innerHTML, open12: hOpen.innerHTML,
  firstFlash, reopenedFlash, unavailableFlash: hfOff.innerHTML, alpha,
  state12: c12.getState(), stateFlash: cf.getState(),
  exports: { explainer: typeof AF.renderProvenanceExplainerHtml, drawer: typeof AF.renderDeepDrawerHtml, lanes: AF.PROVENANCE_LANES.map(l => l.label) },
  generic: AF.renderProvenanceExplainerHtml("<script>x</script>"),
  alphaExplainer: AF.renderProvenanceExplainerHtml("alpha_frontier"),
  override: AF.renderProvenanceExplainerHtml("flashloan", { activeLanes: ["zero_cap_atomic", "nonsense"] }),
  drawer: AF.renderDeepDrawerHtml("k\"", "sum <b>", "<i>inner</i>", { open: true }),
  version: AF.version,
}));
""",
        _frontier_fixtures(),
    )
    lanes = ["Real-PC Local Data", "Offline Model Projection", "Zero-Cap Atomic Live-Ready"]
    assert out["exports"]["explainer"] == "function" and out["exports"]["drawer"] == "function"
    assert out["exports"]["lanes"] == lanes
    assert out["version"] == "23.1.0"

    def one_line_contrast(html: str, panel: str, active: str) -> None:
        m = re.search(r'<div class="fos-explainer fv-explainer" data-fv-explainer="%s" data-fv-provenance-active="([^"]*)"' % panel, html)
        assert m, panel
        assert m.group(1) == active
        block = html[m.start(): html.index("</div>", m.start())]
        positions = [block.index(label) for label in lanes]
        assert positions == sorted(positions), "lanes must read Real-PC vs Offline Model vs Zero-Cap in one line"
        assert block.count(" vs ") == 0 and block.count(">vs<") == 2
        assert "In plain English" in block

    # 12-Pillar
    one_line_contrast(out["first12"], "twelve_pillar", "offline_model")
    assert '<details class="fos-deep-drawer" data-fv-deep-drawer="pillars">' in out["first12"]
    assert "Show all 1 pillars" in out["first12"]
    assert "OFFLINE CALIBRATED MODEL" in out["first12"] and "7/7 Crises Survived" in out["first12"]
    assert "&lt;img src=x" in out["first12"] and "<img src=x" not in out["first12"]
    assert 'data-fv-deep-drawer="pillars" open>' in out["reopened12"], "drawer state survives a live refresh"
    assert 'data-fv-deep-drawer="pillars" open>' in out["open12"]
    assert out["state12"]["pillarCount"] == 1 and out["state12"]["mounted"] is True
    one_line_contrast(out["unavailable12"], "twelve_pillar", "offline_model")
    assert "OFFLINE CALIBRATED MODEL · WARMING" in out["unavailable12"]

    # Flashloan
    one_line_contrast(out["firstFlash"], "flashloan", "offline_model")
    assert 'data-fv-deep-drawer="safety-gates">' in out["firstFlash"]
    assert "Show the 8-gate pre-flight safety checklist · 8/8 PASS" in out["firstFlash"]
    assert "DRY_RUN_PLAN_ONLY" in out["firstFlash"] and "8/8 Safety Gates PASS" in out["firstFlash"]
    assert "Adversarial 5%-Slip/Public Control: BLOCKED" in out["firstFlash"]
    assert "&lt;script&gt;" in out["firstFlash"] and "<script>" not in out["firstFlash"]
    assert 'data-fv-deep-drawer="safety-gates" open>' in out["reopenedFlash"]
    one_line_contrast(out["unavailableFlash"], "flashloan", "offline_model")
    assert out["stateFlash"]["vectorCount"] == 1

    # Alpha Frontier
    one_line_contrast(out["alpha"], "alpha_frontier", "real_pc_local,offline_model")
    assert "Show the exact quant gap diagnosis (2 bottlenecks between the real-PC result and the 200–300% frontier)" in out["alpha"]
    assert 'data-fv-deep-drawer="gap-diagnosis">' in out["alpha"]
    assert "Cost drag" in out["alpha"] and "Maker-only" in out["alpha"]
    assert "&lt;img src=x" in out["alpha"] and "<img src=x" not in out["alpha"]
    assert 'data-v21-benchmark-frontier="1"' in out["alpha"] and "EXACT QUANT GAP DIAGNOSIS" in out["alpha"]

    # Helpers: unknown panel keys and hostile keys are inert and escaped; lanes are validated.
    assert 'data-fv-explainer="&lt;script&gt;x&lt;/script&gt;"' in out["generic"] and "<script>" not in out["generic"]
    assert 'data-fv-provenance-active=""' in out["generic"]
    assert 'data-fv-provenance-active="zero_cap_atomic"' in out["override"]
    assert 'data-fv-prov-lane="zero_cap_atomic" data-active="1" aria-current="true"' in out["override"]
    assert 'data-fv-prov-lane="offline_model" data-active="0"' in out["override"]
    assert 'data-fv-deep-drawer="k&quot;" open>' in out["drawer"] and "sum &lt;b&gt;" in out["drawer"]

    for key in ("first12", "reopened12", "firstFlash", "alpha", "alphaExplainer", "override", "drawer", "generic"):
        _assert_markup_is_safe(out[key])
        assert "NaN" not in out[key] and "undefined" not in out[key], key
