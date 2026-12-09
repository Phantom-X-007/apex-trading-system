"""Wave 54 W54-ATELIER (Pure Lane A, shipped v24.0.0; kept current for v26.10.1 / apex-shell-v26-10-1) — Obsidian x Luminous Sage UI.

Wave 55 rebuilt the atelier as a full design system (tests/test_wave55_atelier_v25_design_system.py): the Wave 54 contracts below
still hold (the six original artworks, the six bento card ids, the radar, the orbital ring, viewer and TERMINAL firewalls); the
Strategies and Go-Live ribbons became full hero stages, and the release lockstep follows the current version.

Verifies offline (zero network, zero live orders, zero Lane B files):
  1. Lockstep v26.10.1 / apex-shell-v26-10-1 across version.py, sw.js, V2 assets (incl. atelier_os.css & atelier_gallery.js),
     data.py, EVGA, and refresh_live_master_app.py + `node --check` on sw.js and every V2 script.
  2. Static CSP / zero-external-URL / balanced-braces / reduced-motion / zero-inline-on*= invariants for
     `atelier_os.css` and `atelier_gallery.js`, plus Node VM XSS escaping & viewer/TERMINAL firewall checks.
  3. All 6 self-hosted `/static/art/*.png` artworks exist on disk with valid PNG headers and are served HTTP 200
     (`image/png`) natively by real `apex.app.server.App` alongside `/v2/atelier_os.css` and `/v2/atelier_gallery.js`.
  4. Headless Chromium Playwright matrix across 1440x900 (desktop), 1280x800 (laptop), and 390x844 (mobile) across
     Home, Strategies, Go-Live, Trading, Risk, and Capital behind strict production CSP `'self'`:
     - Every `/static/art/*.png` `<img>` loads (`complete && naturalWidth > 0`)
     - 0px horizontal overflow across every route x viewport
     - 0 console errors, 0 page errors, 0 failed network/CSP requests
     - Floating centered pill top nav on desktop, floating glass capsule dock on mobile
     - Viewer isolation & `TERMINAL` edition IP firewall strictly enforced.
  5. Security Audit (`7/7 PASS, 0 violations`) and Pure Lane A Guard (`PASS_LANE_A`, 0 Lane B files).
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

ART_FILES = (
    "hero-command-obsidian.png",
    "card-top-profit-vault.png",
    "card-mev-flashloan-reactor.png",
    "card-global-venues-orbit.png",
    "card-gold-mt5-monolith.png",
    "card-neural-radar-terrain.png",
)

BENTO_IDS = (
    "top_profit_vault",
    "mev_reactor",
    "mainnet_orbit",
    "gold_mt5",
    "system_radar",
    "frontier_horizon",
)


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


def _balanced_braces(css: str) -> bool:
    cleaned = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    depth = 0
    in_str: str | None = None
    esc = False
    for ch in cleaned:
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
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
                return False
    return depth == 0 and in_str is None


# ------------------------------------------------------------------------------------------ 1. Lockstep v24.0.0 & SHELL
def test_lockstep_v24_0_0_and_canonical_shell_apex_shell_v24_0():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert V.SHELL != "apex-shell-v26-1-0"

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw
    assert "/v2/atelier_os.css" in sw
    assert "/v2/atelier_gallery.js" in sw
    for art_name in ART_FILES:
        assert f"/static/art/{art_name}" in sw, art_name

    for name in ("atelier_gallery.js", "intel_workbench.js"):
        txt = (V2 / name).read_text(encoding="utf-8")
        assert 'const VERSION = "26.10.1";' in txt, name
    for name in ("edition_studio.js", "alert_triage.js"):
        txt = (V2 / name).read_text(encoding="utf-8")
        assert 'const VERSION = "26.10.1";' in txt, name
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


# ------------------------------------------------------------------------------------------ 2. Static CSP & Node VM Tests
def test_atelier_css_and_js_strict_csp_and_design_invariants():
    css = (V2 / "atelier_os.css").read_text(encoding="utf-8")
    css_low = css.lower()
    assert len(css) > 4000
    assert _balanced_braces(css), "unbalanced braces in atelier_os.css"
    assert "http://" not in css_low and "https://" not in css_low and "@import" not in css_low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}", css)
    for token in ("#050607", "#b7f0b1", "#e3c896", "#ff6b6b", "backdrop-filter", "@media (prefers-reduced-motion: reduce)"):
        assert token in css_low, f"Missing token {token} in atelier_os.css"

    js = (V2 / "atelier_gallery.js").read_text(encoding="utf-8")
    js_low = js.lower()
    assert "http://" not in js_low and "https://" not in js_low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}", js)
    assert "eval(" not in js_low and "new function" not in js_low and "document.write" not in js_low
    assert "fetch(" not in js_low
    assert not re.search(r"\bon[a-z]+\s*=", js_low), "inline event handler found in atelier_gallery.js"

    idx = (V2 / "index.html").read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/v2/atelier_os.css">' in idx
    assert '<script src="/v2/atelier_gallery.js"></script>' in idx
    assert 'id="at-pill-nav"' in idx


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_atelier_gallery_node_vm_xss_viewer_and_terminal_firewall():
    harness = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const ctx = { console };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(src, ctx);
const A = ctx.ApexAtelier;
const out = {
  version: A.VERSION,
  artCount: A.ART_ASSETS.length,
  heroPrime: A.renderHeroHtml({}, { edition: "prime", viewer: false, mainnetArmed: false }),
  heroViewer: A.renderHeroHtml({}, { edition: "prime", viewer: true, mainnetArmed: false }),
  heroTerminal: A.renderHeroHtml({}, { edition: "terminal", viewer: false, mainnetArmed: false }),
  bentoPrime: A.renderBentoDeckHtml({}, { edition: "prime", viewer: false }),
  bentoTerminal: A.renderBentoDeckHtml({}, { edition: "terminal", viewer: false }),
  ribbonTerm: A.renderAtelierRibbonHtml("strategies", {}, { edition: "terminal" }),
  navPrime: A.renderTopPillNavHtml({ sec: "home", tab: "launch" }, { edition: "prime", viewer: false }),
  navViewer: A.renderTopPillNavHtml({ sec: "home", tab: "overview" }, { edition: "prime", viewer: true }),
  navTerminal: A.renderTopPillNavHtml({ sec: "licensed", tab: "overview" }, { edition: "terminal", viewer: false }),
};
process.stdout.write(JSON.stringify(out));
"""
    r = subprocess.run([NODE, "-e", harness, str(V2 / "atelier_gallery.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    res = json.loads(r.stdout)
    assert res["version"] == "26.10.1"
    assert res["artCount"] == 30                                           # Wave 55: 6 originals + 12; Wave 56: + 6 environments + 6 glass plates
    assert "APEX PRIME" in res["heroPrime"] and "Rewriting institutional execution." in res["heroPrime"]
    assert "Live Launch Hub" in res["heroPrime"]
    assert "Investor Room" in res["heroViewer"] and "#/treasury/golive" not in res["heroViewer"]
    assert res["heroTerminal"] == ""
    assert res["bentoTerminal"] == ""
    assert res["ribbonTerm"] == ""
    for bid in BENTO_IDS:
        assert f'data-w54-bento-card="{bid}"' in res["bentoPrime"]
    assert "Go-Live" in res["navPrime"]
    assert "Go-Live" not in res["navViewer"]
    assert "APEX TERMINAL" in res["navTerminal"] and "Strategies" not in res["navTerminal"] and "Go-Live" not in res["navTerminal"]


# ------------------------------------------------------------------------------------------ 3. Real Server Static Art & Assets
def test_real_server_serves_all_six_art_pngs_and_atelier_assets():
    for name in ART_FILES:
        p = ART_DIR / name
        assert p.is_file(), f"Missing artwork {p}"
        raw = p.read_bytes()
        assert raw.startswith(b"\x89PNG\r\n\x1a\n"), f"Invalid PNG header in {name}"
        assert len(raw) > 5_000, f"Artwork unexpectedly tiny: {name}"

    tok = "b" * 40
    srv = S.App(("127.0.0.1", 0), tok)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        for name in ART_FILES:
            url = f"http://127.0.0.1:{port}/static/art/{name}"
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = resp.read()
                assert resp.status == 200
                assert "image/png" in (resp.headers.get("Content-Type") or "").lower()
                assert body.startswith(b"\x89PNG\r\n\x1a\n")

        for asset_path, expected_ct in (("/v2/atelier_os.css", "text/css"), ("/v2/atelier_gallery.js", "javascript")):
            url = f"http://127.0.0.1:{port}{asset_path}"
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = resp.read().decode("utf-8")
                assert resp.status == 200
                assert expected_ct in (resp.headers.get("Content-Type") or "").lower()
                assert "26.10.1" in body
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------------------------ 4. Headless Chromium Playwright Matrix
def test_playwright_wave54_atelier_desktop_laptop_mobile_csp_and_images(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave53UiStub(tmp_path)
    viewports = (
        ("desktop_1440", {"width": 1440, "height": 900}),
        ("laptop_1280", {"width": 1280, "height": 800}),
        ("mobile_390", {"width": 390, "height": 844}),
    )
    owner_routes = (
        ("#/home", '[data-w54-atelier-hero="1"]'),
        ("#/strategies/stacks", '[data-w55-stage="strategies"]'),        # Wave 55: the ribbons became full hero stages
        ("#/treasury/golive", '[data-w55-stage="golive"]'),
        ("#/trade/positions", "#view"),
        ("#/risk/limits", "#view"),
        ("#/treasury/venues", "#view"),
    )

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.1')", timeout=15000)

                    for route_hash, wait_sel in owner_routes:
                        if route_hash != "#/home":
                            page.evaluate("(h) => { location.hash = h; }", route_hash)
                        page.wait_for_selector(wait_sel, state="visible", timeout=15000)
                        page.wait_for_timeout(150)

                        # Verify every /static/art/*.png <img> on the route loaded cleanly
                        img_report = page.evaluate(
                            """() => Array.from(document.querySelectorAll('img[src*="/static/art/"]')).map((img) => ({
                                src: img.getAttribute('src'),
                                complete: img.complete,
                                naturalWidth: img.naturalWidth,
                                naturalHeight: img.naturalHeight,
                            }))"""
                        )
                        if route_hash == "#/home":
                            # Wave 55: the Home hero, the five art bento cards and the rail vault card; Wave 56: + the four quick-action plates
                            assert len(img_report) == 11, f"{vp_name} expected 11 art imgs on Home, got {img_report}"
                            for bid in BENTO_IDS:
                                assert page.locator(f'[data-w54-bento-card="{bid}"]').count() == 1
                            assert page.locator(".at-radar-svg").count() == 1
                            assert page.locator(".at-orbit-ring").count() == 1
                            if vp["width"] > 768:
                                assert page.locator("#at-pill-nav").is_visible()
                                assert "Go-Live" in page.locator("#at-pill-nav").inner_text()
                            else:
                                assert not page.locator("#at-pill-nav").is_visible()
                                tb_box = page.locator("#tabbar").bounding_box()
                                assert tb_box is not None and tb_box["x"] >= 0 and (tb_box["x"] + tb_box["width"]) <= vp["width"] + 1
                        elif route_hash == "#/strategies/stacks":
                            assert len(img_report) == 10, f"{vp_name} {route_hash} expected hero + 8 cards + vault, got {img_report}"
                        elif route_hash == "#/treasury/golive":
                            assert len(img_report) == 3, f"{vp_name} {route_hash} expected hero + orbit + vault, got {img_report}"

                        for rec in img_report:
                            assert rec["complete"] is True and rec["naturalWidth"] > 0, f"{vp_name} {route_hash} broken art img: {rec}"

                        _no_overflow(page, f"{vp_name} owner {route_hash}")
                        assert errors == [] and _real_failures(errors) == [], f"{vp_name} {route_hash} errors: {errors}"
                    ctx.close()

                    # Viewer isolation check
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector('[data-w54-atelier-hero="1"]', state="visible", timeout=15000)
                    page.wait_for_timeout(150)
                    assert "Investor Room" in page.locator('[data-w54-atelier-hero="1"]').inner_text()
                    if vp["width"] > 768:
                        assert "Go-Live" not in page.locator("#at-pill-nav").inner_text()
                    assert page.locator('[data-live-launch-hub="1"]').count() == 0
                    _no_overflow(page, f"{vp_name} viewer #/home")
                    assert errors == [] and _real_failures(errors) == [], f"{vp_name} viewer errors: {errors}"
                    ctx.close()

                    # TERMINAL edition IP firewall check
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(200)
                    assert page.locator("#brand-edition").text_content().startswith("APEX TERMINAL · v26.10.1")
                    assert page.locator('[data-w54-atelier-hero="1"]').count() == 0
                    assert page.locator('[data-w54-atelier-bento="1"]').count() == 0
                    assert page.locator('[data-w54-atelier-ribbon]').count() == 0
                    if vp["width"] > 768:
                        nav_txt = page.locator("#at-pill-nav").inner_text()
                        assert "TERMINAL" in nav_txt and "Go-Live" not in nav_txt and "Strategies" not in nav_txt
                    _no_overflow(page, f"{vp_name} terminal #/licensed")
                    assert errors == [] and _real_failures(errors) == [], f"{vp_name} terminal errors: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 5. Security Audit & Pure Lane A Guard
def test_security_audit_7_of_7_and_pure_lane_a_guard():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]

    lane_res = LG.evaluate_paths([
        *(f"apex/app/static/art/{name}" for name in ART_FILES),
        "apex/app/static/v2/atelier_os.css",
        "apex/app/static/v2/atelier_gallery.js",
        "apex/app/static/v2/index.html",
        "apex/app/static/v2/app.js",
        "apex/app/static/v2/frontier_os.css",
        "apex/app/static/v2/frontier_viz.js",
        "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/v2/alert_triage.js",
        "apex/app/static/v2/edition_studio.js",
        "apex/app/static/sw.js",
        "apex/app/version.py",
        "apex/app/data.py",
        "apex/estate_verticals_gap_auditor.py",
        "scripts/refresh_live_master_app.py",
        "docs/AGENT_HANDOFF.md",
        "tests/test_wave54_atelier_obsidian_ui_v24_0_0.py",
    ])
    assert lane_res["ok"] is True and lane_res["verdict"] == "PASS_LANE_A" and lane_res["lane_b_files"] == [], lane_res
