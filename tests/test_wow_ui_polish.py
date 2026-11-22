"""Offline verification suite for APEX Terminal Visual Polish Layer (wow_skin.css)
and Live Institutional Telemetry Ticker Tape + Inline SVG Icon Kit (ticker_tape.js).

Checks:
1. CSS CSP / zero-CDN / zero-external-URL / balanced-braces / theme & responsive invariants.
2. JS syntax (`node --check`), zero-external-URL, zero-`fetch`, zero-inline-`on*=` invariants.
3. Node VM execution of `ICONS`, `buildTickerItems`, `renderTickerHtml` (XSS escaping + route
   allowlist blocking `javascript:` URLs), and `mountTicker` live-update diffing, tick-flash
   highlighting, pause-on-hover, and allowlisted hash navigation.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import licensing as LIC

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "apex" / "app" / "static" / "v2"
WOW_CSS_PATH = V2 / "wow_skin.css"
TICKER_JS_PATH = V2 / "ticker_tape.js"

REQUIRED_CSS_VARS = (
    "--bg",
    "--card",
    "--raise",
    "--line",
    "--acid",
    "--accent",
    "--up",
    "--down",
    "--warn",
    "--info",
    "--text",
    "--soft",
    "--muted",
)

REQUIRED_CSS_CLASSES = (
    ".wow-bento",
    ".wow-hero",
    ".wow-card",
    ".wow-card-glow",
    ".wow-beacon-live",
    ".wow-beacon-paper",
    ".wow-beacon-halt",
    ".wow-beacon-warn",
    ".tick-flash-up",
    ".tick-flash-down",
    ".wow-ticker-bar",
    ".wow-ticker-track",
    ".wow-ticker-item",
    ".wow-kbd",
    ".wow-grade-a",
    ".wow-grade-b",
    ".wow-grade-c",
    ".wow-grade-d",
    ".wow-slider",
    ".wow-brief",
)

REQUIRED_ICON_NAMES = (
    "terminal",
    "radar",
    "shield",
    "lightning",
    "layers",
    "chart",
    "wallet",
    "globe",
    "sliders",
    "book",
    "alert",
    "check",
    "lock",
)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _check_balanced_braces(css: str) -> tuple[bool, int]:
    cleaned = _strip_css_comments(css)
    depth = 0
    in_str: str | None = None
    escaped = False
    for ch in cleaned:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if in_str:
            if ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False, depth
    return depth == 0 and in_str is None, depth


def _run_node(script: str, tmp_path: Path, args: list[str] | None = None) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = tmp_path / "run_ticker_test.js"
    harness.write_text(script, encoding="utf-8")
    cmd = [node, str(harness), str(TICKER_JS_PATH)] + (args or [])
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


# ------------------------------------------------------------------ 1. wow_skin.css checks
def test_wow_skin_css_zero_external_loads_and_balanced_braces():
    assert WOW_CSS_PATH.is_file(), "wow_skin.css missing"
    css = WOW_CSS_PATH.read_text(encoding="utf-8")
    assert len(css) > 2000

    low = css.lower()
    assert "http://" not in low
    assert "https://" not in low
    assert "@import" not in low
    assert "url(" not in low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.\-]+", css), "external host reference found in wow_skin.css"

    ok, depth = _check_balanced_braces(css)
    assert ok and depth == 0, f"unbalanced CSS braces (final depth={depth})"


def test_wow_skin_css_tokens_themes_motion_and_responsive_breakpoints():
    css = WOW_CSS_PATH.read_text(encoding="utf-8")
    cleaned = _strip_css_comments(css)

    for var_name in REQUIRED_CSS_VARS:
        assert var_name in cleaned, f"missing APEX CSS custom property {var_name}"

    for theme_id in LIC.THEME_PRESETS:
        assert f'[data-theme="{theme_id}"]' in cleaned, f"missing white-label theme hook for {theme_id}"

    for cls in REQUIRED_CSS_CLASSES:
        assert cls in cleaned, f"missing required polish class {cls}"

    assert "radial-gradient(" in cleaned
    assert "color-mix(" in cleaned
    assert "font-variant-numeric: tabular-nums" in cleaned
    assert "animation-play-state: paused" in cleaned
    assert "@media (prefers-reduced-motion: reduce)" in cleaned
    assert re.search(r"@media\s*\(\s*max-width:\s*699px\s*\)", cleaned)
    assert re.search(r"@media\s*\(\s*max-width:\s*400px\s*\)", cleaned)


# ------------------------------------------------------------------ 2. ticker_tape.js static & CSP checks
def test_ticker_tape_js_syntax_and_csp_invariants():
    assert TICKER_JS_PATH.is_file(), "ticker_tape.js missing"
    js = TICKER_JS_PATH.read_text(encoding="utf-8")
    low = js.lower()

    assert "http://" not in low
    assert "https://" not in low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", js), "external host reference in ticker_tape.js"
    assert "fetch(" not in low and not re.search(r"\bfetch\b", low)
    assert "xmlhttprequest" not in low
    assert "websocket" not in low
    assert "eval(" not in low
    assert "new function" not in low
    assert not re.search(r"\bon[a-z]+\s*=", low), "inline on*= handler detected in ticker_tape.js"

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "--check", str(TICKER_JS_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0, res.stderr


# ------------------------------------------------------------------ 3. Node VM exports & ICONS tests
VM_EXPORTS_AND_ICONS_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[2], "utf8");

// 1. CommonJS require
const cjsMod = require(process.argv[2]);

// 2. Browser-like VM context with window + globalThis
const win = {};
const ctx = { window: win, console, Object, Array, String, Number, Boolean, Math, Map, Set, WeakMap, RegExp, Date };
vm.createContext(ctx);
vm.runInContext(code, ctx);

const out = {
  hasCjs: Boolean(cjsMod && typeof cjsMod.buildTickerItems === "function"),
  hasWindow: Boolean(ctx.window.ApexTicker && typeof ctx.window.ApexTicker.mountTicker === "function"),
  hasGlobalThis: Boolean(ctx.ApexTicker && typeof ctx.ApexTicker.renderTickerHtml === "function"),
  iconKeys: Object.keys(cjsMod.ICONS),
  icons: cjsMod.ICONS,
};
process.stdout.write(JSON.stringify(out));
"""


def test_ticker_exports_and_inline_svg_icon_kit(tmp_path):
    res = _run_node(VM_EXPORTS_AND_ICONS_HARNESS, tmp_path)
    assert res["hasCjs"] is True
    assert res["hasWindow"] is True
    assert res["hasGlobalThis"] is True

    assert set(res["iconKeys"]) == set(REQUIRED_ICON_NAMES)
    for name in REQUIRED_ICON_NAMES:
        svg = res["icons"][name]
        assert svg.startswith("<svg ") and svg.endswith("</svg>"), name
        assert "<path " in svg, name
        assert 'aria-hidden="true"' in svg, name
        assert "http://" not in svg.lower() and "https://" not in svg.lower(), name
        assert not re.search(r"\bon[a-z]+\s*=", svg.lower()), name


# ------------------------------------------------------------------ 4. buildTickerItems & renderTickerHtml tests
VM_BUILD_AND_RENDER_HARNESS = r"""
const ticker = require(process.argv[2]);

const richPageData = {
  desk: {
    active: "testnet",
    live: {
      equity: 125400,
      windows: { "1d": { total_pnl: 1420.5 } },
      open: [
        { coin: "BTC", side: "long", value: 95000 },
        { coin: "ETH", side: "short", value: 45000 },
      ],
    },
  },
  cross_venue_matrix: {
    hl_funding_leaders: [
      { coin: "BTC", ann: 0.142, interval_h: 1 },
      { coin: "ETH", ann: -0.068, interval_h: 1 },
      { coin: "SOL", ann: 0.215, interval_h: 1 },
      { coin: "HYPE", ann: 0.483, interval_h: 1 },
      { coin: "DOGE", ann: 0.99, interval_h: 1 },
    ],
    spreads: [
      { coin: "HYPE", long_venue: "binance", short_venue: "hyperliquid", ann_spread: 0.325, long_ann: 0.08, short_ann: 0.405 },
      { coin: "BTC", long_venue: "okx", short_venue: "hyperliquid", ann_spread: 0.112, long_ann: 0.03, short_ann: 0.142 },
    ],
  },
  intafaced_mm: {
    adapter_status: "decoupled_staged",
    ready_modules: 6,
    total_modules: 6,
  },
  investor_tearsheet: {
    ledger_present: true,
    ledger_lines: 271,
  },
};

const haltedData = {
  mainnet: { halt: true, armed: true },
  security: { chained: 271, unproven: 2 },
};

const liveData = {
  mainnet: { armed: true, halt: false },
  portfolio: { nav: 250000, daily_pnl: -840.25, gross_leverage: 1.65, net_leverage: -0.22 },
};

const hostileItems = [
  {
    id: 'xss"><script>alert(1)</script>',
    label: '<img src=x onerror=alert(1)>BTC',
    value: '+42.0%/yr',
    meta: '"><script>alert(2)</script>->hyperliquid',
    tone: 'ok" onclick="alert(3)',
    beacon: 'live" onmouseover="alert(4)',
    icon: '<svg onload=alert(5)>',
    route: 'javascript:alert(1)',
  },
  {
    id: 'bad-proto-1',
    label: 'ETH',
    value: '+5.0%/yr',
    route: 'JAVASCRIPT:void(0)',
  },
  {
    id: 'bad-proto-2',
    label: 'SOL',
    value: '+6.0%/yr',
    route: 'https://evil.example/phish',
  },
  {
    id: 'bad-proto-3',
    label: 'HYPE',
    value: '+7.0%/yr',
    route: 'data:text/html,<script>alert(9)</script>',
  },
  {
    id: 'bad-traversal',
    label: 'ARB',
    value: '+8.0%/yr',
    route: '#/markets/../../etc/passwd',
  },
  {
    id: 'good-route',
    label: 'SAFE',
    value: '+9.0%/yr',
    icon: 'globe',
    tone: 'up',
    route: '#/markets',
  },
];

const hostilePageData = {
  cross_venue_matrix: {
    hl_funding_leaders: [
      { coin: 'BTC<script>alert(1)</script>', ann: 0.25 },
    ],
    spreads: [
      { coin: 'ETH"><img src=x onerror=alert(1)>', long_venue: '<svg/onload=alert(1)>', short_venue: 'hl"onclick="x', ann_spread: 0.44 },
    ],
  },
};

const itemsRich = ticker.buildTickerItems(richPageData);
const itemsHalted = ticker.buildTickerItems(haltedData);
const itemsLive = ticker.buildTickerItems(liveData);
const itemsEmpty = ticker.buildTickerItems(null);
const itemsHostileBuilt = ticker.buildTickerItems(hostilePageData);

const out = {
  itemsRich,
  itemsHalted,
  itemsLive,
  itemsEmpty,
  htmlMarquee: ticker.renderTickerHtml(itemsRich, { marquee: true }),
  htmlStatic: ticker.renderTickerHtml(itemsRich, { reducedMotion: true }),
  htmlHostileItems: ticker.renderTickerHtml(hostileItems, { marquee: false }),
  htmlHostileBuilt: ticker.renderTickerHtml(itemsHostileBuilt, { marquee: false }),
  routeChecks: {
    terminal: ticker.sanitizeRoute("#/terminal"),
    markets: ticker.sanitizeRoute("#/markets"),
    risk: ticker.sanitizeRoute("#/risk"),
    treasury: ticker.sanitizeRoute("#/treasury"),
    marketsArb: ticker.sanitizeRoute("#/markets/arb"),
    coinBtc: ticker.sanitizeRoute("#/coin/BTC"),
    jsProto: ticker.sanitizeRoute("javascript:alert(1)"),
    jsMixed: ticker.sanitizeRoute("  JaVaScRiPt:alert(1)"),
    dataProto: ticker.sanitizeRoute("data:text/html,hi"),
    httpsProto: ticker.sanitizeRoute("https://example.com"),
    protoRel: ticker.sanitizeRoute("//evil.com/x"),
    unknownSec: ticker.sanitizeRoute("#/admin/delete"),
    traversal: ticker.sanitizeRoute("#/risk/../admin"),
    quoteBreak: ticker.sanitizeRoute('#/terminal" onclick="x'),
  },
};
process.stdout.write(JSON.stringify(out));
"""


def test_build_ticker_items_and_render_html_with_xss_and_route_allowlist(tmp_path):
    res = _run_node(VM_BUILD_AND_RENDER_HARNESS, tmp_path)

    # Rich payload extraction
    by_id = {x["id"]: x for x in res["itemsRich"]}
    assert by_id["desk-mode"]["value"] == "PAPER / SHADOW"
    assert by_id["desk-mode"]["beacon"] == "paper"
    assert by_id["desk-mode"]["route"] == "#/terminal"

    assert by_id["port-nav"]["value"] == "$125,400"
    assert by_id["port-nav"]["route"] == "#/treasury"
    assert by_id["port-pnl"]["value"] == "+$1,421"
    assert by_id["port-pnl"]["tone"] == "up"
    assert by_id["port-lev"]["value"] == "1.12x / +0.40x"
    assert by_id["port-lev"]["route"] == "#/risk"

    # Priority coins BTC, ETH, SOL, HYPE prioritized ahead of DOGE
    for coin, expected in (("BTC", "+14.2%/yr"), ("ETH", "-6.8%/yr"), ("SOL", "+21.5%/yr"), ("HYPE", "+48.3%/yr")):
        assert by_id[f"carry-{coin}"]["value"] == expected
    assert "carry-DOGE" not in by_id

    assert by_id["arb-best"]["label"] == "ARB HYPE"
    assert by_id["arb-best"]["value"] == "+32.5%/yr"
    assert by_id["arb-best"]["meta"] == "binance->hyperliquid"
    assert by_id["arb-best"]["route"] == "#/markets"

    assert by_id["intafaced-mm"]["value"] == "6/6 READY"
    assert by_id["intafaced-mm"]["tone"] == "ok"
    assert by_id["intafaced-mm"]["route"] == "#/treasury"

    assert by_id["security-ledger"]["value"] == "271 chained"
    assert by_id["security-ledger"]["meta"] == "0 unproven"
    assert by_id["security-ledger"]["tone"] == "ok"
    assert by_id["security-ledger"]["route"] == "#/risk"

    # Halted & Live modes
    halted_map = {x["id"]: x for x in res["itemsHalted"]}
    assert halted_map["desk-mode"]["value"] == "HALTED"
    assert halted_map["desk-mode"]["beacon"] == "halt"
    assert halted_map["desk-mode"]["route"] == "#/risk"
    assert halted_map["security-ledger"]["meta"] == "2 unproven"
    assert halted_map["security-ledger"]["tone"] == "warn"

    live_map = {x["id"]: x for x in res["itemsLive"]}
    assert live_map["desk-mode"]["value"] == "LIVE"
    assert live_map["desk-mode"]["beacon"] == "live"
    assert live_map["port-pnl"]["value"] == "-$840.25"
    assert live_map["port-pnl"]["tone"] == "down"

    # Empty / null data never crashes or leaks NaN/undefined
    assert len(res["itemsEmpty"]) == 1
    assert res["itemsEmpty"][0]["value"] == "PAPER / SHADOW"
    assert "NaN" not in json.dumps(res["itemsEmpty"])
    assert "undefined" not in json.dumps(res["itemsEmpty"])

    # Marquee vs static reduced-motion HTML
    assert "is-marquee" in res["htmlMarquee"]
    assert 'class="wow-ticker-group wow-ticker-dup" aria-hidden="true"' in res["htmlMarquee"]
    assert "is-static" in res["htmlStatic"]
    assert "wow-ticker-dup" not in res["htmlStatic"]

    # Route allowlist checks
    rc = res["routeChecks"]
    assert rc["terminal"] == "#/terminal"
    assert rc["markets"] == "#/markets"
    assert rc["risk"] == "#/risk"
    assert rc["treasury"] == "#/treasury"
    assert rc["marketsArb"] == "#/markets/arb"
    assert rc["coinBtc"] == "#/coin/BTC"
    for bad_key in ("jsProto", "jsMixed", "dataProto", "httpsProto", "protoRel", "unknownSec", "traversal", "quoteBreak"):
        assert rc[bad_key] is None, f"{bad_key} should be rejected"

    # XSS escaping & javascript: blocking in rendered HTML
    for html in (res["htmlHostileItems"], res["htmlHostileBuilt"]):
        low = html.lower()
        assert "<script" not in low
        assert "<img" not in low
        assert "javascript:" not in low
        assert "https://evil.example" not in low
        assert "data:text/html" not in low
        # Verify no HTML tag carries any inline event handler attribute or forbidden element
        tags = re.findall(r"<[^>]+>", html)
        assert tags, "expected rendered HTML tags"
        for tag in tags:
            tlow = tag.lower()
            assert not re.search(r"\bon[a-z]+\s*=", tlow), f"inline handler leaked into tag: {tag}"
            assert not tlow.startswith("<script") and not tlow.startswith("<img"), f"forbidden tag: {tag}"
            assert "javascript:" not in tlow, f"javascript: URL leaked into tag: {tag}"

    # Safe route in hostile list still renders as an anchor
    assert 'href="#/markets"' in res["htmlHostileItems"]
    # Escaped literal payload is preserved safely as text
    assert "&lt;img src=x onerror=alert(1)&gt;BTC" in res["htmlHostileItems"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in res["htmlHostileBuilt"]


# ------------------------------------------------------------------ 5. mountTicker live diffing, hover pause & navigation
VM_MOUNT_HARNESS = r"""
const ticker = require(process.argv[2]);

function makeContainer() {
  const listeners = {};
  const barClasses = new Set();
  const trackStyleProps = {};
  const barEl = {
    classList: {
      add: (c) => barClasses.add(c),
      remove: (c) => barClasses.delete(c),
      contains: (c) => barClasses.has(c),
    },
  };
  const trackEl = {
    style: {
      setProperty: (k, v) => { trackStyleProps[k] = v; },
    },
  };
  return {
    innerHTML: "",
    listeners,
    barClasses,
    trackStyleProps,
    addEventListener(evt, fn) {
      (listeners[evt] = listeners[evt] || []).push(fn);
    },
    removeEventListener(evt, fn) {
      if (!listeners[evt]) return;
      listeners[evt] = listeners[evt].filter((f) => f !== fn);
    },
    dispatch(evt, payload) {
      for (const fn of (listeners[evt] || [])) fn(payload);
    },
    querySelector(sel) {
      if (sel === ".wow-ticker-bar") return barEl;
      if (sel === ".wow-ticker-track") return trackEl;
      return null;
    },
  };
}

const el = makeContainer();
const loc = { hash: "#/home" };
const navEvents = [];

const snap1 = {
  portfolio: { nav: 100000, daily_pnl: 500, gross_leverage: 1.2, net_leverage: 0.3 },
  cross_venue_matrix: {
    hl_funding_leaders: [
      { coin: "BTC", ann: 0.10 },
      { coin: "ETH", ann: 0.12 },
    ],
    spreads: [
      { coin: "BTC", long_venue: "binance", short_venue: "hyperliquid", ann_spread: 0.15 },
    ],
  },
  intafaced_mm: { ready_modules: 6, total_modules: 6, adapter_status: "decoupled_staged" },
  investor_tearsheet: { ledger_lines: 271 },
};

const snap2 = {
  portfolio: { nav: 102500, daily_pnl: 320, gross_leverage: 1.2, net_leverage: 0.3 },
  cross_venue_matrix: {
    hl_funding_leaders: [
      { coin: "BTC", ann: 0.145 },
      { coin: "ETH", ann: 0.09 },
    ],
    spreads: [
      { coin: "BTC", long_venue: "binance", short_venue: "hyperliquid", ann_spread: 0.15 },
    ],
  },
  intafaced_mm: { ready_modules: 6, total_modules: 6, adapter_status: "decoupled_staged" },
  investor_tearsheet: { ledger_lines: 271 },
};

const ctrl = ticker.mountTicker(el, snap1, {
  locationObj: loc,
  onNavigate: (route, id) => navEvents.push({ route, id }),
});
const html1 = el.innerHTML;
const flashes1 = ctrl.getFlashes();
const clickListenerCountAfterMount1 = (el.listeners.click || []).length;

// Update via mountTicker again (tests WeakMap reuse + zero duplicate listeners + tick flash diff)
const ctrl2 = ticker.mountTicker(el, snap2, {
  locationObj: loc,
  onNavigate: (route, id) => navEvents.push({ route, id }),
});
const html2 = el.innerHTML;
const flashes2 = ctrl2.getFlashes();
const clickListenerCountAfterMount2 = (el.listeners.click || []).length;

// Third update with identical data clears flashes
ctrl2.update(snap2);
const html3 = el.innerHTML;
const flashes3 = ctrl2.getFlashes();

// Pause on hover
el.dispatch("mouseenter", {});
const pausedOnEnter = ctrl2.isPaused();
const hasPausedClassOnEnter = el.barClasses.has("is-paused");
el.dispatch("mouseleave", {});
const pausedOnLeave = ctrl2.isPaused();
const hasPausedClassOnLeave = el.barClasses.has("is-paused");

// Click navigation: allowlisted route succeeds
let preventedGood = false;
el.dispatch("click", {
  preventDefault() { preventedGood = true; },
  target: {
    getAttribute(k) {
      if (k === "data-wow-route") return "#/markets";
      if (k === "data-wow-item-id") return "carry-BTC";
      return null;
    },
  },
});
const hashAfterGood = loc.hash;

// Click navigation: hostile javascript: route is blocked
let preventedBad = false;
el.dispatch("click", {
  preventDefault() { preventedBad = true; },
  target: {
    getAttribute(k) {
      if (k === "data-wow-route") return "javascript:alert(1)";
      if (k === "href") return "javascript:alert(1)";
      if (k === "data-wow-item-id") return "evil";
      return null;
    },
  },
});
const hashAfterBad = loc.hash;

// Destroy cleans up listeners & HTML
ctrl2.destroy();
const clickListenerCountAfterDestroy = (el.listeners.click || []).length;
const htmlAfterDestroy = el.innerHTML;

process.stdout.write(JSON.stringify({
  html1,
  flashes1,
  html2,
  flashes2,
  html3,
  flashes3,
  clickListenerCountAfterMount1,
  clickListenerCountAfterMount2,
  clickListenerCountAfterDestroy,
  trackDur: el.trackStyleProps["--wow-ticker-dur"],
  pausedOnEnter,
  hasPausedClassOnEnter,
  pausedOnLeave,
  hasPausedClassOnLeave,
  preventedGood,
  hashAfterGood,
  preventedBad,
  hashAfterBad,
  navEvents,
  htmlAfterDestroy,
}));
"""


def test_mount_ticker_live_diffing_pause_and_allowlisted_navigation(tmp_path):
    res = _run_node(VM_MOUNT_HARNESS, tmp_path)

    # Initial mount has no flashes
    assert res["flashes1"] == {}
    assert "tick-flash-up" not in res["html1"]
    assert "tick-flash-down" not in res["html1"]
    assert res["clickListenerCountAfterMount1"] == 1
    assert res["trackDur"] and res["trackDur"].endswith("s")

    # Second mount detects rising & falling items without duplicating listeners
    assert res["clickListenerCountAfterMount2"] == 1
    assert res["flashes2"] == {
        "port-nav": "up",
        "port-pnl": "down",
        "carry-BTC": "up",
        "carry-ETH": "down",
    }
    assert "tick-flash-up" in res["html2"]
    assert "tick-flash-down" in res["html2"]

    # Third identical update clears all flashes
    assert res["flashes3"] == {}
    assert "tick-flash-up" not in res["html3"]
    assert "tick-flash-down" not in res["html3"]

    # Pause-on-hover toggles cleanly
    assert res["pausedOnEnter"] is True
    assert res["hasPausedClassOnEnter"] is True
    assert res["pausedOnLeave"] is False
    assert res["hasPausedClassOnLeave"] is False

    # Allowlisted route updates hash; hostile javascript: route is blocked
    assert res["preventedGood"] is True
    assert res["hashAfterGood"] == "#/markets"
    assert res["preventedBad"] is True
    assert res["hashAfterBad"] == "#/markets"
    assert res["navEvents"] == [{"route": "#/markets", "id": "carry-BTC"}]

    # Destroy removes listeners and clears container
    assert res["clickListenerCountAfterDestroy"] == 0
    assert res["htmlAfterDestroy"] == ""


def test_wow_skin_css_white_label_presets_match_licensing():
    css = _strip_css_comments(WOW_CSS_PATH.read_text(encoding="utf-8"))
    for theme_id, preset in LIC.THEME_PRESETS.items():
        m = re.search(r'\[data-theme="' + re.escape(theme_id) + r'"\]\s*\{([^}]*)\}', css)
        assert m, f"missing [data-theme={theme_id!r}] block in wow_skin.css"
        decls = {
            k.strip(): v.strip().lower()
            for k, v in (d.split(":", 1) for d in m.group(1).split(";") if ":" in d)
        }
        for key in REQUIRED_CSS_VARS:
            assert decls.get(key) == preset["css_vars"][key].lower(), (theme_id, key, decls.get(key), preset["css_vars"][key])


VM_REDUCED_MOTION_AND_MODE_HARNESS = r"""
const ticker = require(process.argv[2]);

const el = { innerHTML: "" };
const fakeWin = {
  matchMedia: (q) => ({ matches: q.indexOf("prefers-reduced-motion") !== -1 }),
};

const ctrl = ticker.mountTicker(el, { mode: "paper" }, { windowObj: fakeWin });
const htmlPaper = el.innerHTML;
ctrl.update({ mainnet: { halt: true } });
const flashesToHalt = ctrl.getFlashes();
const htmlHalt = el.innerHTML;
ctrl.update({ mainnet: { armed: true, halt: false } });
const flashesToLive = ctrl.getFlashes();
const htmlLive = el.innerHTML;

process.stdout.write(JSON.stringify({
  htmlPaper,
  flashesToHalt,
  htmlHalt,
  flashesToLive,
  htmlLive,
}));
"""


def test_mount_ticker_reduced_motion_and_desk_mode_transitions(tmp_path):
    res = _run_node(VM_REDUCED_MOTION_AND_MODE_HARNESS, tmp_path)
    assert "is-static" in res["htmlPaper"]
    assert "wow-ticker-dup" not in res["htmlPaper"]
    assert "PAPER / SHADOW" in res["htmlPaper"]

    assert res["flashesToHalt"] == {"desk-mode": "down"}
    assert "HALTED" in res["htmlHalt"]
    assert "tick-flash-down" in res["htmlHalt"]

    assert res["flashesToLive"] == {"desk-mode": "up"}
    assert "LIVE" in res["htmlLive"]
    assert "tick-flash-up" in res["htmlLive"]
