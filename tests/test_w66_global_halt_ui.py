"""W66 (Pure Lane A, v26.10.2 / apex-shell-v26-10-2): the Control Center shows the fleet's GLOBAL_HALT on the funded mainnet loop.

Since #665 the funded mainnet loop holds on state/paper/GLOBAL_HALT (the phone / fleet kill) as on its own state/mainnet/HALT
(apex.live.mainnet.halt_in_place). /api/mainnet used to report only the loop's own HALT, so the Control Center said "not halted" while
GLOBAL_HALT held the loop. Now:
  - /api/mainnet "halt" is what the loop reads; "halt_own", "global_halt" and "halt_by" say which file holds it.
  - The owner is told "Held by the fleet's GLOBAL_HALT (phone / fleet kill) - delete state/paper/GLOBAL_HALT on this host to lift";
    a viewer sees only "halted". Lift halt (which clears only state/mainnet/HALT) is not offered while GLOBAL_HALT holds the loop.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from apex.app import data as D
from apex.app import version as V
from tests.test_wave57_frontend_safety_sw import _Wave57Stub

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
NOTE = "Held by the fleet's GLOBAL_HALT (phone / fleet kill) — delete state/paper/GLOBAL_HALT on this host to lift"


@pytest.fixture()
def mn_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                       # the mainnet module's state paths are relative to the working directory
    from apex.live import mainnet as mn
    return mn


def _flag(p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}", encoding="utf-8")


def test_payload_reports_what_the_loop_reads_and_which_file_holds_it(mn_root):
    mn = mn_root
    out = D.mainnet()
    assert (out["halt"], out["halt_own"], out["global_halt"], out["halt_by"]) == (False, False, False, [])

    _flag(mn.GLOBAL_HALT)                              # the phone's /halt all, nothing else
    out = D.mainnet()
    assert out["halt"] is True and out["halt"] == mn.halt_in_place()
    assert out["halt_own"] is False and out["global_halt"] is True and out["halt_by"] == ["state/paper/GLOBAL_HALT"]

    _flag(mn.HALT)
    out = D.mainnet()
    assert out["halt"] is True and out["halt_own"] is True and out["global_halt"] is True
    assert out["halt_by"] == ["state/mainnet/HALT", "state/paper/GLOBAL_HALT"]

    mn.GLOBAL_HALT.unlink()
    out = D.mainnet()
    assert (out["halt"], out["halt_own"], out["global_halt"], out["halt_by"]) == (True, True, False, ["state/mainnet/HALT"])
    json.dumps(out["halt_by"])                         # relative names only: no absolute path reaches the page


def test_both_front_ends_carry_the_owner_note_and_never_offer_lift_while_global_halt_holds():
    for rel in ("app.js", "v2/app.js"):
        js = (STATIC / rel).read_text(encoding="utf-8")
        assert f'const MN_GLOBAL_HALT_NOTE = "{NOTE}";' in js, rel
        assert "mn.global_halt && !VIEWER" in js or "m.global_halt && !VIEWER" in js, rel        # the owner only
        assert 'act("mainnet.halt", { value: !m.halt }, m.halt ? "Lift halt"' not in js, rel   # the old blind toggle is gone
        assert 'own ? "" : act("mainnet.halt", { value: true }' in js, rel                     # no Lift while GLOBAL_HALT holds
    assert V.VERSION == "26.10.2" and V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in (STATIC / "sw.js").read_text(encoding="utf-8")


VIEWPORTS = (("desktop", 1440, 900), ("mobile", 390, 844))


def _open(browser, stub, route: str, width: int, height: int):
    ctx = browser.new_context(viewport={"width": width, "height": height})
    ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime')); localStorage.setItem('apex2.money', JSON.stringify('live'));")
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(f"{stub.url}/v2/{route}", wait_until="domcontentloaded")
    page.wait_for_selector("#view", state="attached", timeout=15000)
    page.wait_for_timeout(900)
    return ctx, page, errors


def _overflow(page) -> int:
    return page.evaluate("() => Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth)")


def test_playwright_owner_sees_the_global_halt_reason_and_a_viewer_sees_only_halted():
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave57Stub()
    stub.mainnet_body.update({"halt": True, "halt_own": False, "global_halt": True, "halt_by": ["state/paper/GLOBAL_HALT"],
                              "arm_phrase": "ARM MAINNET $30,000", "hard_cap": 50000})
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for name, w, h in VIEWPORTS:
                    stub.role = "owner"
                    ctx, page, errors = _open(browser, stub, "#/treasury/golive", w, h)
                    page.wait_for_selector('[data-global-halt="1"]', state="attached", timeout=15000)
                    view = page.locator("#view").inner_text()
                    assert "Held by the fleet's GLOBAL_HALT (phone / fleet kill)" in view, (name, view[:400])
                    assert "delete state/paper/GLOBAL_HALT on this host to lift" in view
                    btns = [b.inner_text() for b in page.locator('#view button[data-act="mainnet.halt"]').all()]
                    assert btns == ["Also halt this loop"], (name, btns)                     # never "Lift halt" under GLOBAL_HALT
                    assert "HALTED" in page.locator("#halt-slot").inner_text()
                    assert _overflow(page) == 0, (name, "go live", _overflow(page))
                    assert errors == [], (name, errors)
                    ctx.close()

                    ctx, page, errors = _open(browser, stub, "#/risk/limits", w, h)
                    page.wait_for_selector('[data-global-halt="1"]', state="attached", timeout=15000)
                    assert NOTE in page.locator("#view").inner_text()
                    lifts = [b.inner_text() for b in page.locator('#view button[data-act="mainnet.halt"]').all()]
                    assert all("Lift" not in t for t in lifts), (name, lifts)
                    assert _overflow(page) == 0, (name, "risk", _overflow(page))
                    assert errors == [], (name, errors)
                    ctx.close()

                    stub.role = "viewer"                                                  # view-only: halted, nothing more
                    ctx, page, errors = _open(browser, stub, "#/risk/limits", w, h)
                    body = page.locator("body").inner_text()
                    assert "Held by the fleet" not in body and "delete state/paper/GLOBAL_HALT" not in body, name
                    assert "[Mainnet] HALT is active" in body or "HALT" in page.locator("#view").inner_text(), name
                    assert page.locator('[data-global-halt="1"]').count() == 0
                    assert page.locator('button[data-act="mainnet.halt"]').count() == 0
                    assert _overflow(page) == 0, (name, "viewer", _overflow(page))
                    assert errors == [], (name, errors)
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()
