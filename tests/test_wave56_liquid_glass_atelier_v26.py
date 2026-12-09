"""Wave 56 W56-LIQUID-GLASS-ATELIER (Pure Lane A, shipped v26.0.0; kept current for v26.10.1 / apex-shell-v26-10-1) — environments, physical liquid glass and art decks.

The owner's v25 critique: a flat black void gives frosted glass nothing to refract, so every pane read as matte SaaS plastic, hero
scrims smothered the art, quick actions were empty tiles and Trading / Capital / Risk opened onto flat gaps.

Verifies offline (zero network beyond 127.0.0.1, zero live orders, zero Lane B files, no server.py change):
  1. Lockstep v26.10.1 / apex-shell-v26-10-1; all 30 `/static/art/*.png` artworks (18 earlier + 6 full-viewport environments at 16:9 +
     6 high-depth glass plates at 4:3) have valid PNG headers, are precached by sw.js and are served HTTP 200 `image/png` by the real
     `apex.app.server.App`.
  2. Static CSS/JS invariants: one environment rule per workspace room, the TERMINAL ground and card sheen guards, Wave 40-E's
     unblurred `#view .card` kept in the Wave 56 layer, the only image references are self-hosted `/static/art/*.png` plates, no
     external URL, no inline handler, no fetch.
  3. Node VM: `ApexAtelier.envFor` route map and the TERMINAL firewall (`envFor` and every renderer return ""), a floating glass dock
     inside every art card, the art-backed quick actions, the Trading / Capital / Risk decks (present on primary pages only), the new
     plates on the key cards, viewer-safe links, escaping and deterministic markup.
  4. Headless Chromium behind the production CSP at 1440x900, 1280x800 and 390x844: `body[data-at-env]` and the `body::before`
     environment image follow Home / Strategies / Trading / Risk / Capital / Go-Live and clear on the TERMINAL edition; live
     `backdrop-filter: blur(...)` on the equity card, quick actions, art docks, gauge cards, the rail and the header (the phone dock on
     a phone) while `#view .card` stays `none`; every artwork loads; the decks sit between the hero and the page; 0px horizontal
     overflow, 0 console errors, 0 page errors, 0 failed requests, 0 CSP violations; viewer isolation and the TERMINAL firewall.
  5. Security audit 7/7 PASS and the Pure Lane A guard (PASS_LANE_A, 0 Lane B files).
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

ENVS = {
    "command": "bg-env-command.png",
    "alpha": "bg-env-alpha.png",
    "execution": "bg-env-execution.png",
    "aegis": "bg-env-aegis.png",
    "treasury": "bg-env-treasury.png",
    "orbital": "bg-env-orbital.png",
}
PLATES = (
    "art-glass-caustics-card.png",
    "art-venue-liquidity-mesh.png",
    "art-capital-custody-monolith.png",
    "art-alpha-basis-prism.png",
    "art-mev-quantum-core.png",
    "art-risk-aegis-chamber.png",
)
EARLIER = (
    "hero-home-horizon.png", "hero-strategies-constellation.png", "hero-trading-execution.png", "hero-risk-aegis.png",
    "hero-capital-vault.png", "hero-golive-launch.png", "hero-command-obsidian.png", "card-basis-carry.png", "card-top-profit-vault.png",
    "card-options-vol.png", "card-gold-mt5-monolith.png", "card-mev-flashloan-reactor.png", "card-defi-clmm.png",
    "card-prediction-weather.png", "card-global-venues-orbit.png", "card-war-room-radar.png", "card-neural-radar-terrain.png",
    "card-intafaced-mm.png",
)
NEW_ART = tuple(ENVS.values()) + PLATES
ALL_ART = EARLIER + NEW_ART

CSP_RECORDER = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));"


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


# ------------------------------------------------------------------------------------------ 1. Lockstep, 30 artworks, served
def test_lockstep_v26_0_0_and_all_30_artworks_precached():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1" and V.SHELL != "apex-shell-v26-1-0"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw and "apex-shell-v25-0" not in sw
    block = re.search(r"const V2_PRECACHE = \[(.*?)\];", sw, re.S).group(1)
    listed = re.findall(r'"/static/art/([a-z0-9-]+\.png)"', block)
    on_disk = sorted(p.name for p in ART_DIR.glob("*.png"))
    assert sorted(listed) == sorted(ALL_ART) == on_disk and len(listed) == len(set(listed)) == 30
    for name in ("atelier_gallery.js", "intel_workbench.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    for name in ("edition_studio.js", "alert_triage.js"):
        assert 'const VERSION = "26.10.1";' in (V2 / name).read_text(encoding="utf-8"), name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert "v26.10.1" in (V2 / "atelier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert D.FRONTIER_ENGINES_V22_1_VERSION == EVGA.TARGET_CONTROL_CENTER_VERSION == RLM.CONTROL_CENTER_VERSION == "26.10.1"


def test_the_12_new_artworks_are_valid_pngs_and_all_30_are_served_http_200_image_png():
    for name in NEW_ART:
        raw = (ART_DIR / name).read_bytes()
        assert raw.startswith(b"\x89PNG\r\n\x1a\n"), name
        w, h = int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
        if name.startswith("bg-env-"):
            assert (w, h) == (1024, 576), (name, w, h)                    # full-viewport environments, 16:9
        else:
            assert (w, h) == (640, 480), (name, w, h)                     # glass and scene plates, 4:3
        assert 50_000 < len(raw) < 450_000, (name, len(raw))

    srv = S.App(("127.0.0.1", 0), "c" * 40)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        for name in ALL_ART:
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


# ------------------------------------------------------------------------------------------ 2. Static CSS / JS invariants
def test_css_environments_liquid_glass_and_wave40e_contract():
    css = (V2 / "atelier_os.css").read_text(encoding="utf-8")
    body = _strip_comments(css)
    low = body.lower()
    assert "http://" not in low and "https://" not in low and "@import" not in low
    urls = re.findall(r"url\(([^)]*)\)", body)
    assert urls and all(re.fullmatch(r'"/static/art/[a-z0-9-]+\.png"', u) for u in urls), urls
    for env, art in ENVS.items():
        assert f'body[data-at-env="{env}"] {{ --at-env-art: url("/static/art/{art}"); }}' in body, env
    ground = re.search(r"body\[data-edition\]\[data-at-env\]::before \{([^}]*)\}", body).group(1)
    assert "var(--at-env-art)" in ground and "var(--at-veil)" in ground and "cover" in ground
    term = re.search(r'body\[data-edition="terminal"\]\[data-at-env\]::before \{([^}]*)\}', body).group(1)
    assert "url(" not in term, "the licensed TERMINAL ground never carries an internal environment"
    assert re.search(r'html body\[data-edition="terminal"\] #view \.card::before,[^{]*\{[^}]*display: none !important', body)
    # the frontier_os.css ground contract (Wave 40-E) is untouched
    fos = (V2 / "frontier_os.css").read_text(encoding="utf-8")
    fos_ground = re.search(r"body\[data-edition\]::before\s*\{([^}]*)\}", fos).group(1)
    for decl in ("position: fixed", "inset: 0", "z-index: -1", "pointer-events: none", 'content: ""', "var(--fos-void)"):
        assert decl in fos_ground, decl
    assert "background-attachment" not in body, "a fixed attachment repaints the viewport on every scroll"
    # the Wave 56-58 layer: calm dark-obsidian liquid glass on chrome/instruments, cards below the fold never blurred
    w56 = body[body.index("--at-lg-blur:"):]
    assert "--at-lg-blur: blur(24px) saturate(135%) brightness(0.86);" in w56
    m_blur = re.search(r"--at-lg-blur:\s*([^;]+);", w56)
    assert m_blur, "--at-lg-blur declaration missing"
    m_bright = re.search(r"brightness\(\s*([0-9.]+)\s*\)", m_blur.group(1))
    assert m_bright and float(m_bright.group(1)) < 1.0, f"--at-lg-blur must tame brightness (< 1.0): {m_blur.group(1)}"
    m_veil = re.search(r"--at-veil:\s*([^;]+);", w56)
    assert m_veil, "--at-veil declaration missing"
    veil_alphas = [float(a) for a in re.findall(r"rgba\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*([0-9.]+)\s*\)", m_veil.group(1))]
    assert veil_alphas and all(a >= 0.75 for a in veil_alphas), f"--at-veil must darken >= 75%: {veil_alphas}"
    assert "rgba(16, 26, 22, 0.68) 28%, rgba(8, 13, 11, 0.80) 68%, rgba(5, 8, 7, 0.88) 100%" in w56
    assert "rgba(3, 5, 4, 0.28) 34%, rgba(2, 4, 3, 0.82) 100%" in w56
    for edge in ("inset 0 1px 0 rgba(255, 255, 255, 0.34)", "inset 1px 0 0 rgba(214, 248, 210, 0.16)", "inset 0 -1px 0 rgba(0, 0, 0, 0.58)"):
        assert edge in w56, edge
    card = re.search(r"html body #view \.card,\nhtml body #view \.wow-card,\nhtml body #view \.v15-panel \{([^}]*)\}", w56).group(1)
    assert "backdrop-filter: none !important" in card and "-webkit-backdrop-filter: none !important" in card
    assert "rgba(14, 21, 18, 0.84)" in card and "rgba(9, 14, 12, 0.88)" in card and "rgba(6, 10, 9, 0.92)" in card
    dock = re.search(r"html body \.at-art-dock \{([^}]*)\}", w56).group(1)
    assert "backdrop-filter: blur(20px) saturate(180%)" in dock and "border-radius: 16px" in dock and "inset: auto 12px 12px 12px" in dock
    for sel in (".at-w56-deck-grid", ".at-quick-art", ".at-quick-veil", ".at-equity-lens", ".at-spark-well", ".at-gauge-wrap::before", ".at-tele::before"):
        assert sel in w56, sel
    assert "@media (prefers-reduced-transparency: reduce)" in w56 and "@media (prefers-reduced-motion: reduce)" in w56
    assert not re.search(r":is\([^)]*::", body), "pseudo-elements are invalid inside :is()"
    assert not re.search(r"font-weight:\s*(7|8|9)00", css)


def test_js_and_app_wiring_static_invariants():
    js = (V2 / "atelier_gallery.js").read_text(encoding="utf-8")
    jl = js.lower()
    assert "http://" not in jl and "https://" not in jl and "fetch(" not in jl and "xmlhttprequest" not in jl
    assert "eval(" not in jl and "new function" not in jl and "document.write" not in jl and "math.random" not in jl
    assert not re.search(r"\bon[a-z]+\s*=", jl), "inline event handler found in atelier_gallery.js"
    for art in ALL_ART:
        assert f"/static/art/{art}" in js, art
    app = (V2 / "app.js").read_text(encoding="utf-8")
    assert "function applyAtelierEnv(R)" in app and "applyAtelierEnv(R);" in app
    assert 'b.removeAttribute("data-at-env")' in app and "AT.envFor(R, { edition: UI.edition, viewer: VIEWER })" in app
    render = app[app.index("function render() {"):app.index("function render() {") + 2400]
    assert render.index("applyEditionChrome();") < render.index("applyAtelierEnv(R);")
    srv = (ROOT / "apex" / "app" / "server.py").read_text(encoding="utf-8")
    assert "bg-env-" not in srv and "art-glass-caustics" not in srv, "art is served by the existing /static/ route, no server change"


# ------------------------------------------------------------------------------------------ 3. Node VM
_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const ctx = { console }; ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const A = ctx.ApexAtelier;
const prime = { edition: "prime", viewer: false, mainnetArmed: false };
const mm = { edition: "intafaced", viewer: false, mainnetArmed: false };
const viewer = { edition: "prime", viewer: true, mainnetArmed: false };
const armed = { edition: "prime", viewer: false, mainnetArmed: true };
const term = { edition: "terminal", viewer: false };
const routes = {
  home: { sec: "home", tab: "launch" }, overview: { sec: "home", tab: "overview" }, neural: { sec: "home", tab: "neural" },
  strat: { sec: "strategies", tab: "stacks" }, forward: { sec: "strategies", tab: "forward" }, markets: { sec: "markets", tab: "moving" },
  trade: { sec: "trade", tab: "positions" }, terminal: { sec: "terminal", tab: null }, coin: { sec: "coin", tab: null },
  risk: { sec: "risk", tab: "limits" }, war: { sec: "risk", tab: "warroom" }, venues: { sec: "treasury", tab: "venues" },
  licensing: { sec: "treasury", tab: "licensing" }, desk: { sec: "treasury", tab: "desk" }, golive: { sec: "treasury", tab: "golive" },
  intafaced: { sec: "intafaced", tab: null }, system: { sec: "system", tab: "status" }, admin: { sec: "admin", tab: "control" },
  licensed: { sec: "licensed", tab: "overview" }, junk: { sec: "<script>", tab: 7 },
};
const hostile = '<img src=x onerror=alert(1)>"\'';
const keys = ["home", "strategies", "trading", "risk", "capital", "golive", "warroom", "markets", "system", "admin", "intafaced", "neural", "command", "investor"];
const out = { version: A.VERSION, art: A.ART_ASSETS.slice(), envs: Object.assign({}, A.ENVS), env: {}, envMm: {}, envViewer: {}, envTerm: {}, prime: {}, viewer: {}, term: {}, armed: {} };
for (const [k, r] of Object.entries(routes)) {
  out.env[k] = A.envFor(r, prime); out.envMm[k] = A.envFor(r, mm); out.envViewer[k] = A.envFor(r, viewer); out.envTerm[k] = A.envFor(r, term);
}
out.envNull = A.envFor(null, null);
for (const k of keys) { out.prime[k] = A.renderStageHtml(k, {}, prime); out.viewer[k] = A.renderStageHtml(k, {}, viewer); out.term[k] = A.renderStageHtml(k, {}, term); }
out.armed.home = A.renderStageHtml("home", {}, armed);
out.compact = { trading: A.renderStageHtml("trading", {}, { ...prime, compact: true }), capital: A.renderStageHtml("capital", {}, { ...prime, compact: true }) };
out.capitalLive = A.renderStageHtml("capital", {}, { ...prime, live: { capital: { venues: 14, venuesOk: 11 } } });
out.capitalNaN = A.renderStageHtml("capital", {}, { ...prime, live: { capital: { venues: NaN, venuesOk: Infinity } } });
out.riskHalt = A.renderStageHtml("risk", {}, { ...prime, live: { risk: { statusKnown: true, halt: true } } });
out.riskReady = A.renderStageHtml("risk", {}, { ...prime, live: { risk: { statusKnown: true, halt: false, flatten: false } } });
out.riskErr = A.renderStageHtml("risk", {}, { ...prime, live: { risk: { statusKnown: false, statusErr: "HTTP 503", halt: null } } });
out.homeLive = A.renderStageHtml("home", { fleet_bots_count: 11, fleet_bots_total: 11 }, prime);
out.hostile = A.renderEquityCardHtml({ ok: true, label: hostile, src: hostile, equity: 10, pnl: 1, curve: [] }, prime);
out.equityEmpty = A.renderEquityCardHtml({ ok: false, badge: "Live mainnet" }, prime);
out.decksTerm = [A.renderTradingDeckHtml, A.renderCapitalDeckHtml, A.renderRiskDeckHtml].map((f) => typeof f);
out.deterministic = ["home", "trading", "capital", "risk", "strategies", "golive"].every((k) => A.renderStageHtml(k, {}, prime) === A.renderStageHtml(k, {}, prime));
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_node_vm_env_map_terminal_firewall_docks_decks_and_viewer_safety():
    r = subprocess.run([NODE, "-e", _HARNESS, str(V2 / "atelier_gallery.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["version"] == "26.10.1"
    assert sorted(a.rsplit("/", 1)[1] for a in o["art"]) == sorted(ALL_ART) and len(o["art"]) == len(set(o["art"])) == 30
    assert {k: v.rsplit("/", 1)[1] for k, v in o["envs"].items()} == ENVS

    want = {"home": "command", "overview": "command", "neural": "command", "system": "command", "admin": "command",
            "strat": "alpha", "forward": "alpha", "markets": "alpha", "trade": "execution", "terminal": "execution", "coin": "execution",
            "risk": "aegis", "war": "aegis", "venues": "treasury", "licensing": "treasury", "desk": "treasury", "intafaced": "treasury",
            "golive": "orbital", "licensed": "", "junk": "command"}
    assert o["env"] == want and o["envMm"] == want and o["envViewer"] == want
    assert set(o["envTerm"].values()) == {""}, "TERMINAL edition: never an internal environment"
    assert o["envNull"] == "command"

    for k, h in o["term"].items():
        assert h == "", f"TERMINAL edition firewall: {k}"
    for k, h in o["prime"].items():
        assert "/static/art/bg-env-" not in h or k == "home", k               # the environments are the ground, not stage art
        n_cards = len(re.findall(r'class="at-art-card(?=[" ])', h))
        assert h.count('data-w56-dock="1"') == n_cards, f"{k}: every art card carries its floating glass dock"
        assert h.count("at-art-eyebrow-pill") == n_cards, k

    home = o["prime"]["home"]
    for qid, art in (("top_profit", "card-top-profit-vault"), ("mev_fleet", "art-mev-quantum-core"), ("mainnet_probe", "card-global-venues-orbit"),
                     ("risk_aegis", "art-risk-aegis-chamber")):
        assert re.search(r'data-w56-quick="' + qid + r'">\s*<img class="at-quick-art" src="/static/art/' + art + r'\.png"', home), qid
    assert home.count('class="at-quick-veil"') == 4 and home.count('class="at-quick-tag"') == 4 and ">Disarmed</span>" in home
    assert ">Armed</span>" in o["armed"]["home"] and "at-quick-btn is-coral" in o["armed"]["home"]
    assert 'data-w56-quick="investor_room"' in o["viewer"]["home"] and "/static/art/hero-capital-vault.png" in o["viewer"]["home"]
    assert 'data-w56-glass="equity"' in home and 'class="at-spark at-spark-well"' in home and 'data-w56-lens="1"' in home
    assert re.search(r'data-w54-bento-card="mev_reactor"[^>]*>\s*<img class="at-art-card-img" src="/static/art/art-mev-quantum-core\.png"', home)
    assert re.search(r'data-w54-bento-card="gold_mt5"[^>]*>\s*<img class="at-art-card-img" src="/static/art/art-capital-custody-monolith\.png"', home)
    assert '<span class="at-dock-pill is-lead">Rust telemetry —</span>' in home
    assert '<span class="at-dock-pill is-lead">11 Rust bots</span>' in o["homeLive"]

    strat = o["prime"]["strategies"]
    assert re.search(r'data-w55-strategy-card="basis_carry"[^>]*>\s*<img class="at-art-card-img" src="/static/art/art-alpha-basis-prism\.png"', strat)
    assert re.search(r'data-w55-strategy-card="mev_flashloan"[^>]*>\s*<img class="at-art-card-img" src="/static/art/art-mev-quantum-core\.png"', strat)
    assert '<span class="at-dock-pill is-lead">OOS SR +9.88</span> <span class="at-dock-pill">0.2% DD</span>' in strat

    trading = o["prime"]["trading"]
    assert trading.count('data-w56-deck="trading"') == 1 and trading.index('data-w55-stage="trading"') < trading.index('data-w56-deck="trading"')
    for cid, art in (("venue_mesh", "art-venue-liquidity-mesh"), ("rail_routing", "card-global-venues-orbit"), ("pretrade_guards", "art-risk-aegis-chamber")):
        assert re.search(r'data-w56-deck-card="' + cid + r'">\s*<img class="at-art-card-img" src="/static/art/' + art + r'\.png"', trading), cid
    assert trading.count('class="at-dock-chip"') == 7 and "Deterministic cloid" in trading
    capital = o["prime"]["capital"]
    assert capital.count('data-w56-deck="capital"') == 1
    for cid, art in (("custody_vault", "art-capital-custody-monolith"), ("venue_connectivity", "art-venue-liquidity-mesh"), ("intafaced_plane", "card-intafaced-mm")):
        assert re.search(r'data-w56-deck-card="' + cid + r'">\s*<img class="at-art-card-img" src="/static/art/' + art + r'\.png"', capital), cid
    assert 'href="#/treasury/desk"' in capital and "Connectivity check pending" in capital
    assert "14 venues watched" in o["capitalLive"] and "11 answering" in o["capitalLive"]
    assert "NaN" not in o["capitalNaN"] and "Infinity" not in o["capitalNaN"] and "Connectivity check pending" in o["capitalNaN"]
    risk = o["prime"]["risk"]
    assert risk.count('data-w56-deck="risk"') == 1 and risk.index('data-w55-gauges="risk"') < risk.index('data-w56-deck="risk"')
    assert 'data-w56-deck-card="aegis_breakers"' in risk and 'data-w56-deck-card="war_room"' in risk
    assert "Breakers unverified" in risk and "Breakers ready" not in risk
    assert "Breakers ready" in o["riskReady"]
    assert "Breakers unavailable" in o["riskErr"] and "Breakers ready" not in o["riskErr"]
    assert "Breaker in force" in o["riskHalt"]
    assert "data-w56-deck" not in o["compact"]["trading"] and "data-w56-deck" not in o["compact"]["capital"]
    assert 'data-w56-dock="1"' in o["prime"]["golive"] and o["prime"]["golive"].count('class="at-rail-chip"') == 7

    for k, h in o["viewer"].items():                                      # a view-only link never points at an owner page
        assert "#/treasury/golive" not in h and "#/treasury/desk" not in h and "#/admin" not in h and "#/system/control" not in h, k
    assert 'href="#/treasury/licensing"' in o["viewer"]["capital"] and 'href="#/treasury/venues"' in o["viewer"]["trading"]

    assert "<img src=x" not in o["hostile"] and "&lt;img src=x onerror=alert(1)&gt;" in o["hostile"]
    assert "Live mainnet" in o["equityEmpty"] and "at-equity-lens is-live" not in o["equityEmpty"]
    assert o["decksTerm"] == ["function"] * 3 and o["deterministic"] is True


# ------------------------------------------------------------------------------------------ 4. Headless Chromium matrix
ROUTES = (
    ("home", "#/home", "home", "command"),
    ("strategies", "#/strategies/stacks", "strategies", "alpha"),
    ("trading", "#/trade/positions", "trading", "execution"),
    ("risk", "#/risk/limits", "risk", "aegis"),
    ("capital", "#/treasury/venues", "capital", "treasury"),
    ("golive", "#/treasury/golive", "golive", "orbital"),
)
STATE_JS = """() => {
  const before = getComputedStyle(document.body, '::before');
  const bf = (sel) => { const e = Array.from(document.querySelectorAll(sel)).find((x) => x.offsetParent !== null || getComputedStyle(x).position === 'fixed');
    return e ? getComputedStyle(e).backdropFilter : null; };
  const card = document.querySelector('#view .card');
  return { env: document.body.getAttribute('data-at-env'), ground: before.backgroundImage, groundPos: before.position,
           equity: bf('.at-equity'), quick: bf('.at-quick-btn'), dock: bf('.at-art-dock'), gauge: bf('.at-gauge-card'), rail: bf('.rail'),
           header: bf('header.top'), tabbar: bf('.tabbar'), card: card ? getComputedStyle(card).backdropFilter : 'no-card',
           imgs: Array.from(document.querySelectorAll('img[src*="/static/art/"]')).map((i) => ({ src: i.getAttribute('src'), ok: i.complete && i.naturalWidth > 0 })) };
}"""
DECK_ORDER_JS = """(kind) => {
  const v = document.querySelector('#view'), d = v.querySelector('[data-w56-deck="' + kind + '"]'), st = v.querySelector('[data-w55-stage]');
  if (!d || !st) return { ok: false, why: 'missing' };
  const dr = d.getBoundingClientRect(), sr = st.getBoundingClientRect();
  const page = Array.from(v.querySelectorAll(':scope > .card, :scope > section.card, :scope > .row')).filter((c) => c.offsetParent !== null);
  const firstPage = page.length ? Math.min(...page.map((c) => c.getBoundingClientRect().top)) : Infinity;
  return { ok: sr.bottom <= dr.top + 1 && dr.bottom <= firstPage + 1, deck: [dr.top, dr.bottom], stage: sr.bottom, page: firstPage };
}"""


TERMINAL_PAINT_JS = """() => {
  const els = [document.documentElement, document.body, ...document.querySelectorAll('body *')];
  const hits = [];
  for (const e of els) for (const pe of [null, '::before', '::after']) {
    const b = getComputedStyle(e, pe).backgroundImage;
    if (b && b.indexOf('/static/art/') >= 0) hits.push((e.id || e.tagName) + ' ' + String(e.className).slice(0, 40) + ' ' + (pe || ''));
  }
  return { ed: document.body.dataset.edition, env: document.body.hasAttribute('data-at-env'), hits: hits.slice(0, 8) };
}"""


def test_playwright_wave56_environments_glass_decks_matrix(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave53UiStub(tmp_path)
    viewports = (("desktop_1440", {"width": 1440, "height": 900}), ("laptop_1280", {"width": 1280, "height": 800}), ("mobile_390", {"width": 390, "height": 844}))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    phone = vp["width"] <= 768
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/home")
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.1')", timeout=20000)
                    seen: set[str] = set()
                    for name, route_hash, key, env in ROUTES:
                        if route_hash != "#/home":
                            page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_selector(f'[data-w55-stage="{key}"]', state="visible", timeout=15000)
                        page.wait_for_function("(e) => document.body.getAttribute('data-at-env') === e", arg=env, timeout=10000)
                        page.wait_for_function("() => Array.from(document.querySelectorAll('img[src*=\"/static/art/\"]')).every((i) => i.complete)", timeout=15000)
                        page.wait_for_timeout(120)
                        where = f"{vp_name} {name}"
                        s = page.evaluate(STATE_JS)
                        assert s["env"] == env, f"{where}: {s['env']}"
                        assert f"/static/art/{ENVS[env]}" in s["ground"] and s["groundPos"] == "fixed", f"{where}: {s['ground'][:200]}"
                        assert s["card"] in ("none", "no-card"), f"{where}: Wave 40-E keeps #view .card unblurred, got {s['card']}"
                        assert s["dock"] and "blur(" in s["dock"], f"{where}: art dock {s['dock']}"
                        if key == "home":
                            assert s["equity"] and "blur(24px)" in s["equity"], f"{where}: equity {s['equity']}"
                            assert s["quick"] and "blur(24px)" in s["quick"], f"{where}: quick {s['quick']}"
                            assert page.locator('[data-w56-quick] img.at-quick-art').count() == 4, where
                        if key in ("risk", "golive"):
                            assert s["gauge"] and "blur(24px)" in s["gauge"], f"{where}: gauge {s['gauge']}"
                        if phone:
                            assert s["tabbar"] and "blur(24px)" in s["tabbar"], f"{where}: dock {s['tabbar']}"
                        else:
                            assert s["rail"] and "blur(24px)" in s["rail"], f"{where}: rail {s['rail']}"
                            assert s["header"] and "blur(24px)" in s["header"], f"{where}: header {s['header']}"
                        if key in ("trading", "capital", "risk"):
                            page.wait_for_selector(f'[data-w56-deck="{key}"]', state="visible", timeout=10000)
                            order = page.evaluate(DECK_ORDER_JS, key)
                            assert order["ok"], f"{where}: the deck sits between the hero and the page {order}"
                            assert page.locator(f'[data-w56-deck="{key}"] [data-w56-dock="1"]').count() == (2 if key == "risk" else 3), where
                        assert len(s["imgs"]) >= 2, where
                        for rec in s["imgs"]:
                            assert rec["ok"], f"{where} broken art: {rec}"
                            seen.add(rec["src"].rsplit("/", 1)[1])
                        _no_overflow(page, f"owner {where}")
                        assert page.evaluate("() => window.__csp") == [], f"{where}: CSP violations"
                        assert errors == [] and _real_failures(errors) == [], f"{where} errors: {errors}"
                    assert set(PLATES) <= seen, f"{vp_name}: every new glass plate is on a page: {sorted(seen)}"

                    # switching to the TERMINAL edition clears the environment at once
                    page.locator('[data-set-edition="terminal"]:visible').first.click()
                    page.wait_for_function("() => document.body.dataset.edition === 'terminal' && !document.body.hasAttribute('data-at-env')", timeout=15000)
                    page.wait_for_timeout(300)
                    sw_t = page.evaluate(TERMINAL_PAINT_JS)
                    assert sw_t["hits"] == [], f"{vp_name}: TERMINAL (switched) paints internal art {sw_t['hits']}"
                    assert page.locator('#view img[src*="/static/art/"]').count() == 0
                    assert errors == [] and page.evaluate("() => window.__csp") == [], f"{vp_name} switch: {errors}"
                    ctx.close()

                    # viewer isolation: the decks and docks never point a view-only link at an owner page
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));" + CSP_RECORDER)
                    for route_hash, key in (("#/trade/positions", "trading"), ("#/treasury/venues", "capital"), ("#/risk/limits", "risk")):
                        _go(page, stub.url, route_hash)
                        page.wait_for_selector(f'[data-w56-deck="{key}"]', state="visible", timeout=15000)
                        page.wait_for_timeout(150)
                        bad = page.locator('[data-w56-deck] a[href="#/treasury/golive"], [data-w56-deck] a[href="#/treasury/desk"], [data-w56-deck] a[href="#/system/control"]')
                        assert bad.count() == 0, f"{vp_name} viewer {key}"
                        assert page.evaluate("() => document.body.getAttribute('data-at-env')") in ("execution", "treasury", "aegis")
                        _no_overflow(page, f"{vp_name} viewer {key}")
                    assert page.evaluate("() => window.__csp") == [] and errors == [] and _real_failures(errors) == [], f"{vp_name} viewer {errors}"
                    ctx.close()

                    # the licensed TERMINAL edition: no environment, no internal art, no card sheen
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_function("() => document.body.dataset.edition === 'terminal' && document.querySelector('#view').children.length > 0", timeout=20000)
                    page.wait_for_timeout(400)
                    t = page.evaluate(TERMINAL_PAINT_JS)
                    assert t["ed"] == "terminal" and t["env"] is False, t
                    assert t["hits"] == [], f"{vp_name}: TERMINAL paints internal art {t['hits']}"
                    assert page.locator("[data-w55-stage], [data-w56-deck], [data-w56-dock]").count() == 0
                    assert page.locator('#view img[src*="/static/art/"]').count() == 0
                    _no_overflow(page, f"{vp_name} terminal")
                    assert page.evaluate("() => window.__csp") == [] and errors == [] and _real_failures(errors) == [], f"{vp_name} terminal {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


MOBILE_AUDIT_JS = r"""() => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const vis = (el) => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0.5 && r.height > 0.5;
  };
  const R = (el) => {
    const b = el.getBoundingClientRect();
    return { x: +b.x.toFixed(1), y: +b.y.toFixed(1), w: +b.width.toFixed(1), h: +b.height.toFixed(1), r: +b.right.toFixed(1), b: +b.bottom.toFixed(1) };
  };
  const overlaps = (a, b) => (Math.min(a.r, b.r) - Math.max(a.x, b.x)) > 1.5 && (Math.min(a.b, b.b) - Math.max(a.y, b.y)) > 1.5;
  const check = (name, els) => {
    const items = els.filter(vis).map((el) => ({
      t: (el.innerText || el.id || String(el.className || '')).trim().replace(/\s+/g, ' ').slice(0, 28),
      r: R(el), sw: el.scrollWidth, cw: el.clientWidth, sh: el.scrollHeight, ch: el.clientHeight,
    }));
    const ov = [];
    for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) if (overlaps(items[i].r, items[j].r)) ov.push([items[i].t, items[j].t]);
    const clips = items.filter((it) => it.sw > it.cw + 2 || it.sh > it.ch + 2).map((it) => `${it.t}(sw=${it.sw}/cw=${it.cw},sh=${it.sh}/ch=${it.ch})`);
    const off = items.filter((it) => it.r.x < -1 || it.r.r > vw + 1).map((it) => `${it.t}(x=${it.r.x},r=${it.r.r})`);
    return { name, n: items.length, ov, clips, off };
  };
  const hdr = document.querySelector('header.top');
  const hdrEls = hdr ? Array.from(hdr.querySelectorAll(':scope > a, :scope > .titles, :scope > .top-actions > .money, :scope > .top-actions > .book-pick, :scope > .top-actions > button, :scope > .top-actions > span > *')) : [];
  const edOpts = Array.from(document.querySelectorAll('.fos-hud-ed-mobile .at-rail-ed-opt'));
  const pills = Array.from(document.querySelectorAll('.fos-hud-mount .fos-hud-pill'));
  const tabs = Array.from(document.querySelectorAll('#tabbar > a'));
  const subParts = [document.querySelector('.fos-hud-ed-mobile'), document.querySelector('.fos-hud-mount')].filter(Boolean);
  const hud = document.querySelector('.fos-hud');
  const hudR = hud && vis(hud) ? R(hud) : null;
  const iconBtns = ['#btn-cmdk', '#btn-hide', '#btn-help'].map((s) => document.querySelector(s)).filter(vis).map(R);
  return {
    vw, vh, ed: document.body.dataset.edition, hash: location.hash,
    overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - vw,
    minEdH: edOpts.filter(vis).length ? Math.min(...edOpts.filter(vis).map((e) => e.getBoundingClientRect().height)) : 0,
    minPillH: pills.filter(vis).length ? Math.min(...pills.filter(vis).map((e) => e.getBoundingClientRect().height)) : 0,
    minTabH: tabs.filter(vis).length ? Math.min(...tabs.filter(vis).map((e) => e.getBoundingClientRect().height)) : 0,
    hudBleed: Boolean(hudR && pills.filter(vis).length && Math.max(...pills.filter(vis).map((e) => e.getBoundingClientRect().height)) > hudR.h + 2),
    iconBtns,
    groups: [check('hdr', hdrEls), check('sub', subParts), check('ed', edOpts), check('pills', pills), check('tabbar', tabs)],
  };
}"""


def test_playwright_wave58_mobile_nav_editions_zero_overlap_and_sizing(tmp_path: Path):
    """Wave 58 mobile readiness: PRIME/MM/TERM switcher, header controls, alert pills, bottom dock & cmdk across 360/375/390/430px."""
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave53UiStub(tmp_path)
    stub.overview["alert_triage"] = {
        "actionable_live": [
            {"id": "w58_live_1", "severity": "warn", "scope": "live", "text": "Funding skew elevated on BTC", "age_s": 15},
            {"id": "w58_live_2", "severity": "crit", "scope": "live", "text": "HL oracle latency 420ms", "age_s": 5},
        ],
        "stale_feeds": [
            {"id": "w58_stale_1", "severity": "warn", "scope": "system", "text": "MT5 feed stale 18m", "stale": True, "age_s": 1080},
        ],
        "simulated_fixtures": [
            {"id": "w58_sim_1", "severity": "info", "scope": "paper", "text": "Offline fixture replay loaded", "simulated": True, "age_s": 60},
        ],
    }
    stub.overview["intel_workbench"]["alert_triage"] = stub.overview["alert_triage"]
    viewports = (
        ("mobile_360", {"width": 360, "height": 780}),
        ("mobile_375", {"width": 375, "height": 812}),
        ("mobile_390", {"width": 390, "height": 844}),
        ("mobile_430", {"width": 430, "height": 932}),
    )
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));" + CSP_RECORDER)
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector('[data-w55-stage="home"]', state="visible", timeout=15000)
                    page.wait_for_timeout(200)

                    for step, target_ed, want_hash in (
                        ("prime_home", None, "#/home"),
                        ("to_mm", "intafaced", "#/intafaced"),
                        ("to_term", "terminal", "#/licensed"),
                        ("back_prime", "prime", "#/home"),
                    ):
                        if target_ed is not None:
                            btn = page.locator(f'.fos-hud-ed-mobile [data-set-edition="{target_ed}"]').first
                            assert btn.is_visible(), f"{vp_name} {step}: edition button not visible"
                            btn.click()
                            page.wait_for_function("(e) => document.body.dataset.edition === e", arg=target_ed, timeout=10000)
                            page.wait_for_timeout(180)
                        where = f"{vp_name} {step}"
                        res = page.evaluate(MOBILE_AUDIT_JS)
                        assert res["hash"] == want_hash, f"{where}: expected {want_hash}, got {res['hash']}"
                        assert res["overflow"] <= 0, f"{where}: horizontal overflow {res['overflow']}px"
                        assert res["hudBleed"] is False, f"{where}: HUD pill bled outside .fos-hud"
                        assert res["minEdH"] >= 44, f"{where}: edition tap height {res['minEdH']}"
                        assert res["minPillH"] >= 44, f"{where}: alert pill tap height {res['minPillH']}"
                        assert res["minTabH"] >= 44, f"{where}: bottom dock tap height {res['minTabH']}"
                        assert len(res["iconBtns"]) >= 2, f"{where}: missing header icon buttons"
                        widths = {round(b["w"]) for b in res["iconBtns"]}
                        heights = {round(b["h"]) for b in res["iconBtns"]}
                        assert len(widths) == 1 and len(heights) == 1, f"{where}: mismatched header icon sizes {res['iconBtns']}"
                        for g in res["groups"]:
                            assert g["ov"] == [], f"{where} overlap in {g['name']}: {g['ov']}"
                            assert g["clips"] == [], f"{where} clipping in {g['name']}: {g['clips']}"
                            assert g["off"] == [], f"{where} offscreen in {g['name']}: {g['off']}"
                        assert page.evaluate("() => window.__csp") == [], f"{where}: CSP violations"
                        assert errors == [] and _real_failures(errors) == [], f"{where}: {errors}"

                    # Command bar navigation drawer opens cleanly inside mobile viewport and closes with Escape
                    page.locator("#btn-cmdk").click()
                    page.wait_for_function("() => document.querySelector('#cmdk')?.open === true", timeout=5000)
                    cmdk = page.evaluate("() => { const r = document.querySelector('#cmdk').getBoundingClientRect(); return {x: r.x, r: r.right, vw: window.innerWidth}; }")
                    assert cmdk["x"] >= 0 and cmdk["r"] <= cmdk["vw"] + 1, f"{vp_name} cmdk bounds: {cmdk}"
                    page.keyboard.press("Escape")
                    page.wait_for_function("() => document.querySelector('#cmdk')?.open === false", timeout=5000)
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 5. Security audit & Pure Lane A guard
def test_security_audit_7_of_7_and_pure_lane_a_guard():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]
    res = LG.evaluate_paths([
        *(f"apex/app/static/art/{n}" for n in NEW_ART),
        "apex/app/static/v2/atelier_os.css", "apex/app/static/v2/atelier_gallery.js", "apex/app/static/v2/app.js",
        "apex/app/static/v2/alert_triage.js", "apex/app/static/v2/edition_studio.js", "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/v2/frontier_viz.js", "apex/app/static/v2/frontier_os.css", "apex/app/static/sw.js", "apex/app/version.py",
        "apex/app/data.py", "apex/estate_verticals_gap_auditor.py", "scripts/refresh_live_master_app.py", "docs/AGENT_HANDOFF.md",
        "tests/test_wave56_liquid_glass_atelier_v26.py",
    ])
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == [], res
