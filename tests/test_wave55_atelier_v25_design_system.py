"""Wave 55 W55-ATELIER (Pure Lane A, shipped v25.0.0; kept current for v26.10.1 / apex-shell-v26-10-1) — Ground-up Obsidian x Liquid-Glass
Atelier Design System. Wave 56 (tests/test_wave56_liquid_glass_atelier_v26.py) added 12 artworks (30 in all) and swapped five card plates.

Verifies offline (zero network beyond 127.0.0.1, zero live orders, zero Lane B files):
  1. Lockstep v26.10.1 / apex-shell-v26-10-1 across version.py, sw.js (all 30 artworks + atelier_os.css + atelier_gallery.js precached),
     the V2 modules, data.py, EVGA and refresh_live_master_app.py.
  2. All 18 self-hosted `/static/art/*.png` artworks (7 heroes 16:9 + 11 cards 4:3) exist with valid PNG headers and are served
     HTTP 200 `image/png` natively by the real `apex.app.server.App` (no server.py change).
  3. The shell keeps every DOM ID, with ONE command header (capsule nav inside `header.top`), ONE sub-bar (ticker, section chips,
     HUD and health line), the rail edition pill and the rail vault slot; strict CSP / zero-external-URL / light-type invariants.
  4. Node VM: the route -> stage map, a stage for every major workspace, the TERMINAL edition firewall (every renderer returns ""),
     viewer-safe links, XSS escaping, deterministic markup, the honest empty sparkline and empty gauge.
  5. Headless Chromium matrix behind the production CSP `'self'` across Home, Strategies, Trading, Risk, Capital, Go-Live and War Room
     at 1440x900, 1280x800 and 390x844: the page's stage is drawn first, every `/static/art/*.png` image loads
     (`complete && naturalWidth > 0`), 0px horizontal overflow, 0 console errors, 0 page errors, 0 failed requests, 0 CSP violations;
     one header bar on desktop, the floating dock on a phone; viewer isolation and the TERMINAL edition firewall.
  6. Security audit 7/7 PASS and the Pure Lane A guard (PASS_LANE_A, 0 Lane B files).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import security_audit as SA
from apex.app import data as D
from apex.app import server as S
from apex.app import version as V
from scripts import check_lane_guard as LG
from scripts import refresh_live_master_app as RLM
from tests.test_wave40e_frontend_firewall_and_perf import _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import _ctx
from tests.test_wave53_paper_and_mainnet_only_ui import _Wave53UiStub

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
ART_DIR = STATIC / "art"
NODE = shutil.which("node")

HEROES = (
    "hero-home-horizon.png",
    "hero-strategies-constellation.png",
    "hero-trading-execution.png",
    "hero-risk-aegis.png",
    "hero-capital-vault.png",
    "hero-golive-launch.png",
    "hero-command-obsidian.png",
)
CARDS = (
    "card-basis-carry.png",
    "card-top-profit-vault.png",
    "card-options-vol.png",
    "card-gold-mt5-monolith.png",
    "card-mev-flashloan-reactor.png",
    "card-defi-clmm.png",
    "card-prediction-weather.png",
    "card-global-venues-orbit.png",
    "card-war-room-radar.png",
    "card-neural-radar-terrain.png",
    "card-intafaced-mm.png",
)
ART_FILES = HEROES + CARDS

SHELL_IDS = ("rail", "rail-links", "fos-edition-slot", "at-pill-nav", "at-pill-nav-wrap", "page-title", "page-sub", "money", "book-pick",
             "book-select", "btn-cmdk", "btn-hide", "btn-help", "golive-slot", "halt-slot", "wow-ticker", "fos-hud-slot", "health-line", "tabs",
             "view", "tabbar", "drawer", "drawer-title", "drawer-close", "drawer-body", "scrim", "cmdk", "cmdk-input", "cmdk-list", "toasts",
             "confirm", "confirm-form", "cf-title", "cf-body", "cf-phrase-wrap", "cf-phrase", "cf-input", "cf-cancel", "cf-ok", "brand-tagline",
             "brand-edition", "who")

CSP_RECORDER = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));"


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def _balanced_braces(css: str) -> bool:
    depth = 0
    for ch in re.sub(r"/\*.*?\*/", "", css, flags=re.S):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


# ------------------------------------------------------------------------------------------ 1. Lockstep v26.10.1 & SHELL
def test_lockstep_v25_0_0_and_shell_apex_shell_v25_0_precaches_all_18_artworks():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1" and V.SHELL != "apex-shell-v26-1-0"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw and "apex-shell-v24-0" not in sw and "apex-shell-v25-0" not in sw
    block = re.search(r"const V2_PRECACHE = \[(.*?)\];", sw, re.S).group(1)
    listed_art = re.findall(r'"/static/art/([a-z0-9-]+\.png)"', block)
    assert set(ART_FILES) <= set(listed_art) and len(listed_art) == len(set(listed_art)) == 30          # Wave 56: 18 + 12
    assert '"/v2/atelier_os.css"' in block and '"/v2/atelier_gallery.js"' in block
    for name in ("atelier_gallery.js", "intel_workbench.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    for name in ("edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert "v26.10.1" in (V2 / "atelier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.1"
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.1"
    assert RLM.CONTROL_CENTER_VERSION == "26.10.1"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"{path.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------ 2. 18 artworks on disk and served
def test_all_18_artworks_exist_and_are_served_http_200_image_png_by_the_real_server():
    assert len(set(ART_FILES)) == 18
    for name in ART_FILES:
        raw = (ART_DIR / name).read_bytes()
        assert raw.startswith(b"\x89PNG\r\n\x1a\n"), name
        w, h = int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
        assert w >= 760 and h >= 560, (name, w, h)
        assert (w / h > 1.7) if name.startswith("hero-") else (1.25 < w / h < 1.45), (name, w, h)
        assert 10_000 < len(raw) < 400_000, (name, len(raw))           # optimized: the 18 together stay small enough to precache

    srv = S.App(("127.0.0.1", 0), "c" * 40)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        for name in ART_FILES:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/art/{name}", timeout=5) as resp:
                body = resp.read()
                assert resp.status == 200, name
                assert "image/png" in (resp.headers.get("Content-Type") or "").lower(), name
                assert body == (ART_DIR / name).read_bytes(), name
        for asset, ct in (("/v2/atelier_os.css", "text/css"), ("/v2/atelier_gallery.js", "javascript")):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{asset}", timeout=5) as resp:
                assert resp.status == 200 and ct in (resp.headers.get("Content-Type") or "").lower()
                assert "26.10.1" in resp.read().decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------------------------ 3. Shell structure & static invariants
def test_index_keeps_every_id_with_one_header_one_subbar_and_the_rail_slots():
    html = (V2 / "index.html").read_text(encoding="utf-8")
    for i in SHELL_IDS:
        assert html.count(f'id="{i}"') == 1, i
    header = html[html.index('<header class="top">'):html.index("</header>")]
    for i in ("page-title", "page-sub", "at-pill-nav-wrap", "at-pill-nav", "money", "btn-cmdk", "btn-hide", "btn-help", "golive-slot", "halt-slot"):
        assert f'id="{i}"' in header, f"{i} belongs to the one command header"
    assert header.index('id="page-title"') < header.index('id="at-pill-nav"') < header.index('id="money"')
    sub = html[html.index('<div id="at-subbar"'):html.index('<main id="view"')]
    for i in ("wow-ticker", "tabs", "fos-hud-slot", "health-line"):
        assert f'id="{i}"' in sub, f"{i} belongs to the one sub-bar"
    rail = html[html.index('<nav class="rail"'):html.index('<div class="main">')]
    assert rail.index('class="mark"') < rail.index('id="fos-edition-slot"') < rail.index('id="rail-links"') < rail.index('id="at-rail-vault-slot"') < rail.index('class="rail-foot"')
    assert '<link rel="stylesheet" href="/v2/atelier_os.css">' in html and '<script src="/v2/atelier_gallery.js"></script>' in html
    assert "<script>" not in html and not re.search(r"\son[a-z]+\s*=", html)


def test_atelier_css_and_js_csp_and_light_type_invariants():
    css = (V2 / "atelier_os.css").read_text(encoding="utf-8")
    low = css.lower()
    assert _balanced_braces(css), "unbalanced braces in atelier_os.css"
    assert "http://" not in low and "https://" not in low and "@import" not in low
    # Wave 56: the only image references are the self-hosted environment and glass plates (CSP img-src 'self')
    urls = re.findall(r"url\(([^)]*)\)", re.sub(r"/\*.*?\*/", "", css, flags=re.S))
    assert urls and all(re.fullmatch(r'"/static/art/[a-z0-9-]+\.png"', u) for u in urls), urls
    for token in ("#050607", "#b7f0b1", "#8ee89c", "#d6f8d2", "#e3c896", "blur(24px) saturate(145%)", "@media (prefers-reduced-motion: reduce)",
                  "@media (max-width: 768px)", "rgba(5, 6, 7, 0.96) 100%", ".at-stage", ".at-art-card", ".at-gauge", ".at-rail-ed", ".at-vault", ".tabbar"):
        assert token in low, token
    assert not re.search(r"font-weight:\s*(7|8|9)00", css), "no heavy SaaS weights in the design system"
    display = re.search(r"\.at-display \{([^}]*)\}", css).group(1)
    assert re.search(r"font-weight:\s*300", display), "display headlines are light (300)"
    assert not re.search(r":is\([^)]*::", css), "pseudo-elements are invalid inside :is()"

    js = (V2 / "atelier_gallery.js").read_text(encoding="utf-8")
    jl = js.lower()
    assert "http://" not in jl and "https://" not in jl and "fetch(" not in jl and "xmlhttprequest" not in jl
    assert "eval(" not in jl and "new function" not in jl and "document.write" not in jl and "math.random" not in jl
    assert not re.search(r"\bon[a-z]+\s*=", jl), "inline event handler found in atelier_gallery.js"
    for art in ART_FILES:
        assert f"/static/art/{art}" in js, art


# ------------------------------------------------------------------------------------------ 4. Node VM: stages, firewall, escaping
_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const ctx = { console }; ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const A = ctx.ApexAtelier;
const prime = { edition: "prime", viewer: false, mainnetArmed: false };
const viewer = { edition: "prime", viewer: true, mainnetArmed: false };
const term = { edition: "terminal", viewer: false };
const keys = ["home", "strategies", "trading", "risk", "capital", "golive", "warroom", "markets", "system", "admin", "intafaced", "neural", "command", "investor"];
const hostile = '<img src=x onerror=alert(1)>"\'';
const out = {
  version: A.VERSION, art: A.ART_ASSETS.slice(),
  map: {
    home: A.stageFor({ sec: "home", tab: "launch" }, prime), overview: A.stageFor({ sec: "home", tab: "overview" }, prime),
    neural: A.stageFor({ sec: "home", tab: "neural" }, prime), trade: A.stageFor({ sec: "trade", tab: "positions" }, prime),
    closed: A.stageFor({ sec: "trade", tab: "closed" }, prime), strat: A.stageFor({ sec: "strategies", tab: "stacks" }, prime),
    risk: A.stageFor({ sec: "risk", tab: "limits" }, prime), war: A.stageFor({ sec: "risk", tab: "warroom" }, prime),
    venues: A.stageFor({ sec: "treasury", tab: "venues" }, prime), golive: A.stageFor({ sec: "treasury", tab: "golive" }, prime),
    desk: A.stageFor({ sec: "treasury", tab: "desk" }, prime), markets: A.stageFor({ sec: "markets", tab: "moving" }, prime),
    system: A.stageFor({ sec: "system", tab: "status" }, prime), intafaced: A.stageFor({ sec: "intafaced", tab: null }, prime),
    terminal: A.stageFor({ sec: "terminal", tab: null }, prime), coin: A.stageFor({ sec: "coin", tab: null }, prime),
    licensed: A.stageFor({ sec: "licensed", tab: "overview" }, prime), termEd: A.stageFor({ sec: "home", tab: "launch" }, term),
  },
  prime: {}, viewer: {}, term: {},
  hostile: A.renderStageHtml("trading", {}, { ...prime, live: { trading: { lens: hostile, positions: 3, gross: 1.25 } } })
    + A.renderStageHtml("home", {}, { ...prime, live: { equity: { ok: true, label: hostile, src: hostile, equity: 1234.5, pnl: -12, curve: [[1, 1], [2, 3]] } } }),
  hidden: A.renderStageHtml("home", {}, { ...prime, live: { equity: { ok: true, hide: true, equity: 98765.43, pnl: 4321, day: 10, curve: [] } } }),
  spark: { empty: A.sparkSvg([], "ALL"), one: A.sparkSvg([[1700000000000, 5]], "1D"), two: A.sparkSvg([[1700000000000, 5], [1700000600000, 9]], "1D"),
           window: A.sparkSvg([[1600000000000, 1], [1700000000000, 2], [1700000600000, 3]], "1D") },
  emptyGauges: A.renderRiskGaugesHtml({}),
  liveGauges: A.renderRiskGaugesHtml({ dd: -0.05, ddLimit: 0.1, margin: 0.2, marginLimit: 0.8, halt: true }),
  pillOwner: A.renderRailEditionPillHtml("intafaced", { viewer: false }), pillViewer: A.renderRailEditionPillHtml("intafaced", { viewer: true }),
  vaultOwner: A.renderRailVaultHtml(prime), vaultViewer: A.renderRailVaultHtml(viewer), vaultTerm: A.renderRailVaultHtml(term),
  navItems: A.renderTopPillNavHtml({ sec: "home" }, { edition: "prime", items: [{ label: "Home", href: "#/home", on: true }, { label: hostile, href: "javascript:alert(1)", on: false }] }),
};
for (const k of keys) {
  out.prime[k] = A.renderStageHtml(k, {}, prime);
  out.viewer[k] = A.renderStageHtml(k, {}, viewer);
  out.term[k] = A.renderStageHtml(k, {}, term);
}
out.deterministic = A.renderStageHtml("home", {}, prime) === A.renderStageHtml("home", {}, prime) && A.renderStageHtml("golive", {}, prime) === A.renderStageHtml("golive", {}, prime);
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_vm_stage_map_firewall_viewer_links_escaping_and_honest_empty_states():
    r = subprocess.run([NODE, "-e", _HARNESS, str(V2 / "atelier_gallery.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["version"] == "26.10.1"
    assert set(ART_FILES) <= {a.rsplit("/", 1)[1] for a in o["art"]} and len(o["art"]) == len(set(o["art"])) == 30

    m = o["map"]
    assert m["home"] == {"key": "home", "compact": False} and m["overview"]["key"] == "home"
    assert m["neural"] == {"key": "neural", "compact": True}
    assert m["trade"] == {"key": "trading", "compact": False} and m["closed"] == {"key": "trading", "compact": True}
    assert m["strat"] == {"key": "strategies", "compact": False} and m["risk"] == {"key": "risk", "compact": False}
    assert m["war"] == {"key": "warroom", "compact": True} and m["golive"] == {"key": "golive", "compact": False}
    assert m["venues"] == {"key": "capital", "compact": False} and m["desk"]["key"] == "intafaced"
    assert m["markets"]["key"] == "markets" and m["system"]["key"] == "system" and m["intafaced"]["key"] == "intafaced"
    assert m["terminal"] is None and m["coin"] is None and m["licensed"] is None and m["termEd"] is None

    for k, h in o["prime"].items():
        assert f'data-w55-stage="{k}"' in h, k
        assert re.search(r'<img class="at-stage-art" src="/static/art/[a-z0-9-]+\.png"', h), k
    for k, h in o["term"].items():
        assert h == "", f"TERMINAL edition firewall: {k} must render nothing"
    home = o["prime"]["home"]
    assert 'data-w54-atelier-hero="1"' in home and 'data-w55-equity="1"' in home and 'data-w55-quick="1"' in home
    assert 'data-w55-timeline="1"' in home and home.count('class="at-radar-svg"') == 1 and home.count('class="at-orbit-ring"') == 1
    for bid in ("top_profit_vault", "mev_reactor", "mainnet_orbit", "gold_mt5", "system_radar", "frontier_horizon"):
        assert f'data-w54-bento-card="{bid}"' in home, bid
    for r_ in ("1D", "1W", "1M", "1Y", "ALL"):
        assert f'data-at-range="{r_}"' in home
    strat = o["prime"]["strategies"]
    assert strat.count("data-w55-strategy-card=") == 8 and "OOS SR +9.88" in strat and "Alpha" in strat and "architecture." in strat
    assert o["prime"]["risk"].count("data-w55-gauge=") == 3 and o["prime"]["golive"].count("data-w55-gauge=") == 3
    assert "data-w55-orbit=\"1\"" in o["prime"]["golive"] and o["prime"]["golive"].count('class="at-rail-chip"') == 7

    for k, h in o["viewer"].items():                                      # a view-only link is never pointed at an owner page
        assert "#/treasury/golive" not in h and "#/admin" not in h and "#/intafaced" not in h, k
    assert "Investor Room" in o["viewer"]["home"] and "Live Launch Hub" in o["prime"]["home"]

    hostile = o["hostile"]
    assert "<img src=x" not in hostile and "onerror=alert" not in hostile.replace("onerror=alert(1)&gt;", "")
    assert "&lt;img src=x onerror=alert(1)&gt;" in hostile
    assert "98,765" not in o["hidden"] and "$••••" in o["hidden"] and "4,321" not in o["hidden"]
    assert o["deterministic"] is True

    sp = o["spark"]
    assert "at-spark-flat" in sp["empty"] and "at-spark-flat" in sp["one"] and "at-spark-line" not in sp["one"]
    assert "at-spark-line" in sp["two"] and "at-spark-dot" in sp["two"]
    line_d = re.search(r'class="at-spark-line[^"]*" d="([^"]+)"', sp["window"]).group(1)
    assert line_d.count("L") == 1 and line_d.startswith("M0.0 "), "1D keeps only the last day of the curve"
    assert "at-gauge-arc" not in o["emptyGauges"].split('data-w55-gauge="killswitch"')[0], "no reading draws an empty ring"
    assert o["emptyGauges"].count("No reading yet") == 2
    assert "50% of the stop used" in o["liveGauges"] and "HALT" in o["liveGauges"] and "at-gauge--coral" in o["liveGauges"]

    assert re.findall(r'data-set-edition="([a-z]+)"', o["pillOwner"]) == ["prime", "intafaced", "terminal"]
    assert re.findall(r'data-set-edition="([a-z]+)"', o["pillViewer"]) == ["prime", "terminal"]
    assert 'aria-pressed="true"' in o["pillOwner"] and ">MM<" in o["pillOwner"]
    assert 'href="#/treasury/golive"' in o["vaultOwner"] and "DISARMED" in o["vaultOwner"]
    assert 'href="#/treasury/licensing"' in o["vaultViewer"] and "#/treasury/golive" not in o["vaultViewer"]
    assert o["vaultTerm"] == ""
    assert "javascript:" not in o["navItems"] and "&lt;img" in o["navItems"] and 'aria-current="page"' in o["navItems"]


# ------------------------------------------------------------------------------------------ 5. Headless Chromium matrix
ROUTES = (
    ("home", "#/home", "home"),
    ("strategies", "#/strategies/stacks", "strategies"),
    ("trading", "#/trade/positions", "trading"),
    ("risk", "#/risk/limits", "risk"),
    ("capital", "#/treasury/venues", "capital"),
    ("golive", "#/go-live", "golive"),                                    # the Wave 55 short address
    ("warroom", "#/war-room", "warroom"),                                 # the Wave 55 short address
)
STAGE_FIRST_JS = """(key) => {
  const v = document.querySelector('#view'), st = v && v.querySelector('[data-w55-stage="' + key + '"]');
  if (!st) return { ok: false, why: 'no stage' };
  const top = st.getBoundingClientRect().top;
  const before = Array.from(v.children).filter((c) => c.offsetParent !== null && !c.contains(st) && c.getBoundingClientRect().bottom <= top + 1);
  return { ok: before.length === 0, why: before.map((c) => c.className).join(' | ') };
}"""
IMG_JS = """() => Array.from(document.querySelectorAll('img[src*="/static/art/"]')).map((i) => ({ src: i.getAttribute('src'), complete: i.complete, w: i.naturalWidth }))"""


def test_playwright_wave55_matrix_desktop_laptop_mobile_csp_images_overflow(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave53UiStub(tmp_path)
    viewports = (("desktop_1440", {"width": 1440, "height": 900}), ("laptop_1280", {"width": 1280, "height": 800}), ("mobile_390", {"width": 390, "height": 844}))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/home")
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.1')", timeout=20000)
                    seen_art: set[str] = set()
                    for name, route_hash, key in ROUTES:
                        if route_hash != "#/home":
                            page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_selector(f'[data-w55-stage="{key}"]', state="visible", timeout=15000)
                        page.wait_for_function("() => Array.from(document.querySelectorAll('img[src*=\"/static/art/\"]')).every((i) => i.complete)", timeout=15000)
                        page.wait_for_timeout(120)
                        where = f"{vp_name} {name}"
                        first = page.evaluate(STAGE_FIRST_JS, key)
                        assert first["ok"], f"{where}: the stage must open the page, found before it: {first['why']}"
                        imgs = page.evaluate(IMG_JS)
                        assert len(imgs) >= 2, f"{where}: {imgs}"
                        for rec in imgs:
                            assert rec["complete"] is True and rec["w"] > 0, f"{where} broken art: {rec}"
                            seen_art.add(rec["src"].rsplit("/", 1)[1])
                        if vp["width"] > 768:
                            assert page.locator("header.top #at-pill-nav").is_visible(), where
                            assert page.locator("#at-pill-nav .at-pill-link.on").count() == 1, where
                            hb = page.locator("header.top").bounding_box()
                            assert hb is not None and hb["height"] <= 80, f"{where}: one calm header bar, got {hb}"
                            pill = page.locator("#fos-edition-slot .at-rail-ed").bounding_box()
                            assert pill is not None and pill["height"] <= 40, f"{where}: the edition switch is one slim pill, got {pill}"
                            assert page.locator("#at-rail-vault-slot .at-vault").is_visible(), where
                            assert not page.locator("#tabbar").is_visible(), where
                        else:
                            assert not page.locator("#at-pill-nav").is_visible() and not page.locator("#rail").is_visible(), where
                            tb = page.locator("#tabbar").bounding_box()
                            assert tb is not None and tb["x"] >= 0 and tb["x"] + tb["width"] <= vp["width"] + 1, f"{where}: dock {tb}"
                            assert tb["y"] + tb["height"] <= vp["height"] + 1, f"{where}: the dock floats inside the screen {tb}"
                        _no_overflow(page, f"owner {where}")
                        assert page.evaluate("() => window.__csp") == [], f"{where}: CSP violations"
                        assert errors == [] and _real_failures(errors) == [], f"{where} errors: {errors}"
                    hero_seen = {a for a in seen_art if a.startswith("hero-")}
                    assert {"hero-home-horizon.png", "hero-strategies-constellation.png", "hero-trading-execution.png", "hero-risk-aegis.png",
                            "hero-capital-vault.png", "hero-golive-launch.png"} <= hero_seen, f"{vp_name}: {sorted(seen_art)}"
                    # Wave 56 moved #1 Basis Carry and #3 BVOL onto the new high-depth plates (the old cards now dress the Admin and Markets banners)
                    assert {"art-alpha-basis-prism.png", "art-glass-caustics-card.png", "card-defi-clmm.png", "card-prediction-weather.png",
                            "card-war-room-radar.png", "card-global-venues-orbit.png"} <= seen_art, f"{vp_name}: {sorted(seen_art)}"
                    ctx.close()

                    # Viewer isolation: the investor room instead of the launch hub, no Go-Live anywhere in the chrome
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector('[data-w55-stage="home"]', state="visible", timeout=15000)
                    page.wait_for_timeout(150)
                    assert "Investor Room" in page.locator('[data-w55-stage="home"]').inner_text()
                    assert page.locator('[data-w55-stage] a[href="#/treasury/golive"], .at-deck-section a[href="#/treasury/golive"], #at-pill-nav a[href="#/treasury/golive"], #at-rail-vault-slot a[href="#/treasury/golive"]').count() == 0
                    assert page.locator('#at-rail-vault-slot a[href="#/treasury/licensing"]').count() == 1
                    assert page.locator('[data-set-edition="intafaced"]').count() == 0
                    _no_overflow(page, f"{vp_name} viewer")
                    assert page.evaluate("() => window.__csp") == [] and errors == [] and _real_failures(errors) == [], f"{vp_name} viewer {errors}"
                    ctx.close()

                    # TERMINAL edition IP firewall: no stage, no artwork, no vault, nothing private in the chrome
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(300)
                    assert page.evaluate("() => document.body.dataset.edition") == "terminal"
                    assert page.locator("[data-w55-stage], [data-w54-atelier-hero], [data-w54-atelier-bento]").count() == 0
                    assert page.locator('#view img[src*="/static/art/"]').count() == 0
                    assert page.locator("#at-rail-vault-slot .at-vault").count() == 0
                    assert page.locator("#halt-slot a, #halt-slot button, #golive-slot a").count() == 0
                    _no_overflow(page, f"{vp_name} terminal")
                    assert page.evaluate("() => window.__csp") == [] and errors == [] and _real_failures(errors) == [], f"{vp_name} terminal {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 6. Security audit & Pure Lane A guard
def test_security_audit_7_of_7_and_pure_lane_a_guard():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]
    res = LG.evaluate_paths([
        *(f"apex/app/static/art/{n}" for n in ART_FILES),
        "apex/app/static/v2/atelier_os.css", "apex/app/static/v2/atelier_gallery.js", "apex/app/static/v2/index.html",
        "apex/app/static/v2/app.js", "apex/app/static/v2/alert_triage.js", "apex/app/static/v2/edition_studio.js",
        "apex/app/static/v2/intel_workbench.js", "apex/app/static/v2/frontier_viz.js", "apex/app/static/v2/frontier_os.css",
        "apex/app/static/sw.js", "apex/app/version.py", "apex/app/data.py", "apex/estate_verticals_gap_auditor.py",
        "scripts/refresh_live_master_app.py", "docs/AGENT_HANDOFF.md", "tests/test_wave55_atelier_v25_design_system.py",
    ])
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == [], res
