"""Tests for APEX Frontier v19.0.0: Server Investor Preview RBAC, Live SSE Streaming & Auto-Ticking Paper Shadow."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request

import pytest

from apex.app import apex2_data as A2
from apex.app import controls as C
from apex.app import data as D
from apex.app import remote as R
from apex.app import server as S
from apex.app import stream as ST
from apex.app import trading as T
from apex.app import version as V
from apex.fund import apex_grand_combined_main_stack as gm
from apex.fund import grand_main_live_shadow as shadow
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_stream import Fake, _poller

ADDR = "0x" + "ab12" * 10
STATIC = Path(__file__).resolve().parents[1] / "apex" / "app" / "static"
V2 = STATIC / "v2"


def _seed_grand_main_state(
    base: Path,
    *,
    as_of_utc: str = "2026-11-24T10:06:24Z",
    latest_bar_date: str = "2026-11-23",
    nav_usd: str = "414542.07",
    gross_leverage: float = 3.64,
    regime: str = "TREND_EXPANSION",
    entries: int = 3,
    cap_usd: float = 30_000.0,
) -> Path:
    gm_dir = base / "state" / "paper" / "grand_main_stack"
    gm_dir.mkdir(parents=True, exist_ok=True)
    (gm_dir / "ENABLED").write_text("enabled\n", encoding="utf-8")
    (base / "state" / "mainnet").mkdir(parents=True, exist_ok=True)
    (base / "state" / "mainnet" / "config.json").write_text(
        json.dumps({"cap_usd": cap_usd}), encoding="utf-8"
    )
    fwd_path = gm_dir / "forward_shadow_latest.json"
    fwd_path.write_text(
        json.dumps({
            "schema_version": shadow.SCHEMA_VERSION,
            "engine_id": shadow.ENGINE_ID,
            "engine_version": "19.0.0",
            "status": "ACTIVE_FORWARD_SHADOW_TICK",
            "as_of_utc": as_of_utc,
            "latest_bar_date": latest_bar_date,
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "hl_only_snapshot": {
                "active_sleeves": 1,
                "ending_nav_usd": "235366.17",
                "gross_leverage": 0.72,
                "target_weights": {"core_hl_carry_binance_ranked": 0.72},
            },
            "all_exchanges_separate_snapshot": {
                "active_sleeves": 2,
                "ending_nav_usd": nav_usd,
                "exact_conservation": True,
                "gross_leverage": gross_leverage,
                "regime": regime,
                "target_weights": {
                    "core_hl_carry_binance_ranked": 0.728,
                    "founder_superatr_gold_mt5_2bp": 0.728,
                },
                "venue_collateral_shares": {
                    "ic_markets_mt5": 0.4621,
                    "hyperliquid_perp": 0.2770,
                    "binance_cex": 0.1505,
                    "okx_bybit_cex": 0.1004,
                    "hip3_builder": 0.005,
                    "deribit_defi_pred": 0.005,
                },
            },
            "ledger_verification": {
                "valid": True,
                "entries": entries,
                "head_sha256": "38d35983dca86b09" + "0" * 48,
                "error": None,
            },
        }),
        encoding="utf-8",
    )
    return fwd_path


def _seed_fresh_live_dirs(
    base: Path,
    mtime: float,
    bar_iso: str = "2026-11-23T08:00:00Z",
    d1_iso: str = "2026-11-22T00:00:00Z",
) -> None:
    for rel, row in (
        ("data/hl/live/d1/BTC.csv", f"open_time,close\n{d1_iso},91000.0\n"),
        ("data/hl/live/funding/BTC.csv", f"timestamp,fundingRate\n{bar_iso},0.0001\n"),
    ):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(row, encoding="utf-8")
        os.utime(p, (mtime, mtime))


# ------------------------------------------------------------------------------------------------ 1. Version & SW
def test_v19_version_sw_and_frontier_asset_wiring(server):
    assert V.VERSION == "26.10.0"
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION     # the server reports its own version

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw
    assert "frontier_viz" in sw

    p_code, p_body, _ = _req(server, "/v2/", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    assert p_code == 200 and 'src="/v2/frontier_viz.js?v=' in p_body.decode("utf-8")


# ------------------------------------------------------------------------------------------------ 2. Owner downgrade & RBAC
def test_x_apex_view_as_viewer_downgrades_owner_get_and_html(server, root, monkeypatch):
    _seed_grand_main_state(root)
    A2._cache.clear()
    monkeypatch.setattr(R, "self_check", lambda: {"ok": True})
    monkeypatch.setattr(
        T,
        "desk",
        lambda: {
            "active": "testnet",
            "live": {
                "ok": True,
                "address": ADDR,
                "equity": 12345.0,
                "raw": {"secret_exchange_blob": True},
                "closed_all": [{"coin": "BTC"}],
                "transfers": [{"usd": 1000}],
                "history": {"allTime": []},
                "flows": {"net": 0.0, "events": [[1, 100.0]]},
            },
            "mainnet": {"ok": False, "error": f"wallet {ADDR} not armed"},
        },
    )

    owner_hdr = {"X-APEX-Token": TOKEN}
    preview_hdr = {"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"}

    # Owner normal access succeeds on owner-only routes and sees owner cockpit cap
    assert _req(server, "/api/audit", headers=owner_hdr)[0] == 200
    assert _req(server, "/api/phone", headers=owner_hdr)[0] == 200
    assert _req(server, "/api/admin/control-plane", headers=owner_hdr)[0] == 200
    code, body, _ = _req(server, "/api/cockpit", headers=owner_hdr)
    assert code == 200
    ck_owner = json.loads(body)
    assert ck_owner["role"] == "owner"
    assert ck_owner["grand_main_stack"]["owner_mainnet_cap_usd"] == 30_000.0

    # Owner with X-APEX-View-As: viewer is strictly downgraded
    for path in ("/api/audit", "/api/phone", "/api/logs", "/api/admin/control-plane"):
        code, body, _ = _req(server, path, headers=preview_hdr)
        assert code == 403, (path, code, body)

    code, body, _ = _req(server, "/api/cockpit", headers=preview_hdr)
    assert code == 200
    ck_view = json.loads(body)
    assert ck_view["role"] == "viewer"
    assert ck_view["default_workspace"] == "family_office_lp"
    assert all(w["can_control"] is False and w["force_read_only"] is True for w in ck_view["workspaces"])
    assert "owner_mainnet_cap_usd" not in ck_view["grand_main_stack"]
    hl_row = next(v for v in ck_view["grand_main_stack"]["venue_split_100k"] if v["venue_id"] == "hyperliquid_perp")
    assert "$30,000" not in hl_row["execution_status"]

    code, body, _ = _req(server, "/api/desk", headers=preview_hdr)
    assert code == 200
    dk_view = json.loads(body)
    for k in S.VIEWER_DROP:
        assert k not in dk_view["live"]
    assert "events" not in dk_view["live"]["flows"]
    assert ADDR not in body.decode("utf-8")
    assert dk_view["live"]["address"] == ADDR[:6] + "…" + ADDR[-4:]
    assert ADDR[:6] + "…" + ADDR[-4:] in dk_view["mainnet"]["error"]

    # HTML page routes honor ?preview=investor and X-APEX-View-As: viewer for authenticated owner
    ck = {"Cookie": f"{S.COOKIE}={TOKEN}"}
    code, html_own, _ = _req(server, "/v2/", headers=ck)
    assert code == 200 and b'<meta name="apex-role" content="owner">' in html_own
    code, html_q, _ = _req(server, "/v2/?preview=investor", headers=ck)
    # W63 E2 (#620): the owner's own preview renders the OWNER page in preview mode (Exit and HALT stay reachable);
    # its API reads carry X-APEX-View-As and get the viewer projection, as asserted above.
    assert code == 200 and b'<meta name="apex-role" content="owner">' in html_q
    assert b'<meta name="apex-preview" content="investor">' in html_q
    code, html_h, _ = _req(server, "/", headers={**ck, "X-APEX-View-As": "viewer"})
    assert code == 200 and b'<meta name="apex-role" content="viewer">' in html_h

    # for_viewer("/api/cockpit", ...) scrubs panel_modes to investor-only across all shapes without mutating input
    orig_list = {"role": "owner", "panel_modes": ["operator", "investor", "research"]}
    scrub_list = S.for_viewer("/api/cockpit", orig_list)
    assert scrub_list["panel_modes"] == ["investor"]
    assert orig_list["panel_modes"] == ["operator", "investor", "research"]

    orig_dicts = {"role": "owner", "panel_modes": [{"id": "operator"}, {"id": "investor", "label": "Investor"}]}
    scrub_dicts = S.for_viewer("/api/cockpit", orig_dicts)
    assert scrub_dicts["panel_modes"] == [{"id": "investor", "label": "Investor"}]

    orig_map = {"role": "owner", "panel_modes": {"operator": {"a": 1}, "investor": {"b": 2}}}
    scrub_map = S.for_viewer("/api/cockpit", orig_map)
    assert scrub_map["panel_modes"] == {"investor": {"b": 2}}


def test_x_apex_view_as_viewer_blocks_post_and_audits(server, root):
    hdr = {
        "X-APEX-Token": TOKEN,
        "X-APEX-View-As": "viewer",
        "Content-Type": "application/json",
    }
    # W63 E2 (#620): lifting a halt (anything but a risk reduction) stays refused from the preview...
    body = {"action": "runner.halt", "params": {"target": "paper", "value": False}}
    code, out, _ = _req(server, "/api/control", "POST", body, hdr)
    assert code == 403
    payload = json.loads(out)
    assert payload == {"ok": False, "error": "Investor preview mode is read-only."}
    assert not (D.EXEC / "paper" / "HALT").exists()
    # ...while HALT itself is never blocked by the preview
    code, _, _ = _req(server, "/api/control", "POST", {"action": "runner.halt", "params": {"target": "paper", "value": True}}, hdr)
    assert code != 403

    code_sd, out_sd, _ = _req(server, "/api/shutdown", "POST", {}, hdr)
    assert code_sd == 403
    assert json.loads(out_sd) == {"ok": False, "error": "Investor preview mode is read-only."}

    tail = C.audit_tail(5)
    assert any(e.get("action") == "investor_preview.refused" and e.get("ok") is False for e in tail)


def test_forged_view_as_owner_on_viewer_token_never_escalates(server, root, phones, monkeypatch):
    _, _, vtok = phones
    _seed_grand_main_state(root)
    A2._cache.clear()
    monkeypatch.setattr(
        T,
        "desk",
        lambda: {"live": {"ok": True, "address": ADDR, "raw": {"x": 1}, "transfers": [1]}},
    )

    forged = {"X-APEX-Token": vtok, "X-APEX-View-As": "owner"}
    for path in ("/api/audit", "/api/phone", "/api/logs", "/api/admin/control-plane"):
        assert _req(server, path, headers=forged)[0] == 403

    code, body, _ = _req(server, "/api/cockpit", headers=forged)
    assert code == 200
    ck = json.loads(body)
    assert ck["role"] == "viewer"
    assert "owner_mainnet_cap_usd" not in ck["grand_main_stack"]

    code, body, _ = _req(server, "/api/desk", headers=forged)
    assert code == 200
    dk = json.loads(body)
    assert "raw" not in dk["live"] and "transfers" not in dk["live"]
    assert ADDR not in body.decode("utf-8")

    # Forged HTML page preview=owner or header X-APEX-View-As: owner stays viewer
    code, html_v, _ = _req(
        server,
        "/v2/?preview=owner",
        headers={"Cookie": f"{S.COOKIE}={vtok}", "X-APEX-View-As": "owner"},
    )
    assert code == 200 and b'<meta name="apex-role" content="viewer">' in html_v

    # Forged POST never executes
    post_body = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
    code, out, _ = _req(
        server,
        "/api/control",
        "POST",
        post_body,
        {**forged, "Content-Type": "application/json"},
    )
    assert code == 403 and "view-only" in json.loads(out)["error"]
    assert not (D.EXEC / "paper" / "HALT").exists()


# ------------------------------------------------------------------------------------------------ 3. Stream + Grand Main
class _AddrFake(Fake):
    def overview(self):
        o = super().overview()
        o["health"]["bad"] = [f"wallet {ADDR} moved 2 % of open interest"]
        return o


def test_stream_includes_grand_main_rfc8259_fail_closed_and_view_as_viewer(server, root, phones, monkeypatch):
    _, _, vtok = phones
    fwd_p = _seed_grand_main_state(root)
    with ST._GM_LOCK:
        ST._GM_CACHE["sig"] = None
        ST._GM_CACHE["val"] = None

    p = _poller(_AddrFake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=0.45, keepalive_s=0.15)
    monkeypatch.setattr(ST, "POLLER", p)

    # 1. ?once=1 includes valid grand_main + app_version, strict RFC-8259 JSON
    code, body, _ = _req(server, "/api/stream?once=1", headers={"X-APEX-Token": TOKEN})
    assert code == 200
    snap = json.loads(body)
    assert json.dumps(snap, allow_nan=False)
    assert snap["app_version"] == S.VERSION      # the stream reports the version the server runs
    gm_s = snap["grand_main"]
    assert isinstance(gm_s, dict)
    assert gm_s["status"] == "ACTIVE_FORWARD_SHADOW_TICK"
    assert gm_s["as_of_utc"] == "2026-11-24T10:06:24Z"
    assert gm_s["latest_bar_date"] == "2026-11-23"
    assert gm_s["nav_usd"] == pytest.approx(414542.07)
    assert gm_s["gross_leverage"] == pytest.approx(3.64)
    assert gm_s["regime"] == "TREND_EXPANSION"
    assert gm_s["ledger_entries"] == 3
    assert gm_s["ledger_valid"] is True
    assert gm_s["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert gm_s["live_order_capable"] is False

    # 2. Shared alert text is masked for both the owner stream and the viewer projection.
    req_own = urllib.request.Request(
        f"http://127.0.0.1:{server.port}/api/stream",
        headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": TOKEN},
    )
    with urllib.request.urlopen(req_own, timeout=5) as r:
        own_sse = r.read().decode("utf-8")
    assert ADDR not in own_sse
    own_frames = [f for f in own_sse.split("\n\n") if "event: tick" in f]
    owner_alerts = json.loads(own_frames[-1].split("data: ", 1)[1])["alerts"]
    assert any(ADDR[:6] + "…" + ADDR[-4:] in a["text"] for a in owner_alerts)

    req_pv = urllib.request.Request(
        f"http://127.0.0.1:{server.port}/api/stream?view_as=viewer",
        headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": TOKEN},
    )
    with urllib.request.urlopen(req_pv, timeout=5) as r:
        assert r.status == 200
        pv_sse = r.read().decode("utf-8")
    pv_frames = [f for f in pv_sse.split("\n\n") if "event: tick" in f]
    assert pv_frames, pv_sse[:300]
    assert ADDR not in pv_sse
    last_pv = json.loads(pv_frames[-1].split("data: ", 1)[1])
    assert any(ADDR[:6] + "…" + ADDR[-4:] in a["text"] for a in last_pv["alerts"])
    assert last_pv["grand_main"]["live_order_capable"] is False

    # Owner ?once=1&view_as=viewer is also masked
    code, body_once_pv, _ = _req(server, "/api/stream?once=1&view_as=viewer", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and ADDR not in body_once_pv.decode("utf-8")

    # Forged viewer ?view_as=owner NEVER unmasks SSE or once=1
    req_v = urllib.request.Request(
        f"http://127.0.0.1:{server.port}/api/stream?view_as=owner",
        headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": vtok, "X-APEX-View-As": "owner"},
    )
    with urllib.request.urlopen(req_v, timeout=5) as r:
        v_sse = r.read().decode("utf-8")
    assert ADDR not in v_sse and "event: tick" in v_sse

    # 3. Fail-closed None on NaN, tampered live_order_capable, corrupt JSON, or missing file
    fwd_p.write_text('{"status":"ACTIVE","execution_mode":"PAPER_SHADOW_ONLY","live_order_capable":false,"all_exchanges_separate_snapshot":{"gross_leverage":NaN}}', encoding="utf-8")
    assert ST._grand_main() is None

    fwd_p.write_text(json.dumps({"status": "ACTIVE", "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": True}), encoding="utf-8")
    assert ST._grand_main() is None

    fwd_p.write_text("{not-json", encoding="utf-8")
    assert ST._grand_main() is None

    fwd_p.unlink()
    assert ST._grand_main() is None


# ------------------------------------------------------------------------------------------------ 4. live.js Node VM
LIVE_V19_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const VOID = new Set(["br", "img", "input", "meta", "link", "hr", "wbr", "col", "source"]);
const unesc = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, "&");
class N {
  constructor(tag, text) { this.tagName = tag ? tag.toUpperCase() : "#text"; this.nodes = []; this.parentNode = null; this.attrs = {}; this.text = text || "";
    this.style = { setProperty(k, v) { this[k] = v; } }; this.hidden = false; this.anims = 0; this.ls = {}; }
  get children() { return this.nodes.filter((n) => n.tagName !== "#text"); }
  get firstChild() { return this.nodes[0] || null; }
  get id() { return this.attrs.id || ""; } set id(v) { this.attrs.id = String(v); }
  get className() { return this.attrs.class || ""; } set className(v) { this.attrs.class = String(v); }
  get content() { return this.attrs.content; }
  get dataset() { const d = {}; for (const [k, v] of Object.entries(this.attrs)) if (k.startsWith("data-")) d[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v; return d; }
  get classList() { const n = this; const l = () => n.className.split(/\s+/).filter(Boolean);
    return { contains: (c) => l().includes(c), add: (c) => { if (!l().includes(c)) n.className = l().concat([c]).join(" "); }, remove: (c) => { n.className = l().filter((x) => x !== c).join(" "); } }; }
  setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.nodes.push(c); return c; }
  insertBefore(c, ref) { if (!ref) return this.appendChild(c); if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.nodes.splice(this.nodes.indexOf(ref), 0, c); return c; }
  removeChild(c) { const i = this.nodes.indexOf(c); if (i >= 0) this.nodes.splice(i, 1); c.parentNode = null; return c; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  get textContent() { return this.tagName === "#text" ? unesc(this.text) : this.nodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.nodes = []; if (String(v)) this.appendChild(new N(null, String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;"))); }
  get innerHTML() { return this.nodes.map((n) => n.outer()).join(""); }
  set innerHTML(h) { this.nodes.forEach((n) => (n.parentNode = null)); this.nodes = []; parse(String(h), this); }
  outer() { if (this.tagName === "#text") return this.text; const t = this.tagName.toLowerCase(), a = Object.entries(this.attrs).map(([k, v]) => ` ${k}="${v}"`).join("");
    return VOID.has(t) ? `<${t}${a}>` : `<${t}${a}>${this.innerHTML}</${t}>`; }
  all() { const out = []; const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } }; walk(this); return out; }
  querySelectorAll(sel) { return this.all().filter((e) => sel.split(",").some((s) => matches(e, s.trim(), this))); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) { for (let e = this; e && e.tagName; e = e.parentNode) if (e.tagName !== "#DOC" && matches(e, sel)) return e; return null; }
  animate() { this.anims++; return {}; }
  addEventListener(k, f) { (this.ls[k] = this.ls[k] || []).push(f); }
}
function parse(h, root) {
  const st = [root], re = /<!--[\s\S]*?-->|<\/([a-zA-Z][\w:-]*)\s*>|<([a-zA-Z][\w:-]*)((?:\s+[^\s=>\/]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = re.exec(h))) {
    const top = st[st.length - 1];
    if (m[1]) { const t = m[1].toUpperCase(); for (let i = st.length - 1; i > 0; i--) if (st[i].tagName === t) { st.length = i; break; } }
    else if (m[2]) { const e = new N(m[2]); for (const a of (m[3] || "").matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) e.attrs[a[1]] = a[2] === undefined ? "" : a[2];
      top.appendChild(e); if (!m[4] && !VOID.has(m[2].toLowerCase())) st.push(e); }
    else if (m[5]) top.appendChild(new N(null, m[5]));
  }
}
function compound(e, s) {
  const m = s.match(/^([a-zA-Z0-9*]*)((?:[#.][\w-]+|\[[^\]]+\])*)$/);
  if (m[1] && m[1] !== "*" && e.tagName !== m[1].toUpperCase()) return false;
  for (const p of m[2].match(/[#.][\w-]+|\[[^\]]+\]/g) || []) {
    if (p[0] === "#" && e.id !== p.slice(1)) return false;
    if (p[0] === "." && !e.classList.contains(p.slice(1))) return false;
    if (p[0] === "[") { const a = p.slice(1, -1).match(/^([\w-]+)(?:="?([^"]*)"?)?$/); const v = e.getAttribute(a[1]); if (v === null || (a[2] !== undefined && v !== a[2])) return false; }
  }
  return true;
}
function matches(e, sel, scope) {
  const parts = sel.trim().split(/\s+/);
  if (!compound(e, parts[parts.length - 1])) return false;
  let i = parts.length - 2, a = e.parentNode;
  while (i >= 0 && a && a !== scope && a.tagName !== "#DOC") { if (compound(a, parts[i])) i--; a = a.parentNode; }
  return i < 0;
}
const input = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const DOC = new N("#doc"); DOC.tagName = "#DOC";
parse(`<html><head><meta name="apex-token" content="tok"></head><body><div class="shell"><div class="main"><header class="top"><div class="money" id="money"><button data-money="testnet" aria-pressed="true">Testnet</button></div></header><main id="view"><span data-live="drawdown">2.0%</span><span data-live="gm_nav"></span><span data-live="gm_gross"></span><span data-live="gm_regime"></span><span data-live="gm_tick"></span></main></div></div><div id="toasts"></div></body></html>`, DOC);
const dispatched = [];
class FakeCustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } }
const document = {
  querySelector: (s) => DOC.querySelector(s), querySelectorAll: (s) => DOC.querySelectorAll(s), getElementById: (i) => DOC.querySelector("#" + i),
  createElement: (t) => new N(t), body: DOC.querySelector("body"), hidden: false, ls: {},
  addEventListener(k, f) { (this.ls[k] = this.ls[k] || []).push(f); },
  dispatchEvent(ev) { dispatched.push({ type: ev.type, detail: ev.detail }); return true; },
};
const calls = [], chunks = [], waiting = [];
const push = (s) => { const b = Buffer.from(s, "utf8"); if (waiting.length) waiting.shift()({ value: b, done: false }); else chunks.push(b); };
const reader = { read: () => chunks.length ? Promise.resolve({ value: chunks.shift(), done: false }) : new Promise((r) => waiting.push(r)) };
function fetch(url, o) {
  calls.push({ url, headers: (o || {}).headers || {} });
  if (calls.length === 1) return Promise.resolve({ ok: true, status: 200, body: { getReader: () => reader } });
  return new Promise(() => {});
}
const sess = input.preview ? { apexPreview: "investor" } : {};
const sessionStorage = { getItem: (k) => (k in sess ? sess[k] : null) };
const location = { hash: "#/home" };
const window = { location, innerWidth: 1280, matchMedia: () => ({ matches: true, addEventListener() {} }), addEventListener() {}, requestAnimationFrame: (f) => setTimeout(() => f(Date.now()), 1) };
class MO { observe() {} disconnect() {} }
const ctx = { document, window, location, fetch, sessionStorage, CustomEvent: FakeCustomEvent, TextDecoder, AbortController, setTimeout, clearTimeout, setInterval, console, Promise, Buffer, MutationObserver: MO, Date, Math, JSON, Object, Array, String, Number, Map, Set, isFinite, encodeURIComponent, decodeURIComponent, Infinity };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const frame = (s) => `id: ${s.seq}\nevent: tick\ndata: ${JSON.stringify(s)}\n\n`;
(async () => {
  push("retry: 3000\n\n" + frame(input.snap));
  await new Promise((r) => setTimeout(r, 150));
  const kpis = Object.fromEntries(DOC.querySelector("#view").querySelectorAll("[data-live]").map((e) => [e.getAttribute("data-live"), e.textContent]));
  process.stdout.write(JSON.stringify({ calls, kpis, dispatched }));
  process.exit(0);
})();
"""


def test_live_js_drawdown_grand_main_event_and_investor_preview(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    now_ms = int(time.time() * 1000)
    # Initial read equity=9800 with displayed drawdown=2.0% -> implied peak=10000; equity_live=9500 -> live drawdown=5.0%
    snap = {
        "v": 1,
        "ok": True,
        "seq": 1,
        "at": now_ms,
        "poll_s": 3,
        "app_version": "19.0.0",
        "grand_main": {
            "status": "ACTIVE_FORWARD_SHADOW_TICK",
            "as_of_utc": datetime.fromtimestamp(now_ms / 1000 - 120, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_bar_date": "2026-11-23",
            "nav_usd": 414542.07,
            "gross_leverage": 3.64,
            "regime": "TREND_EXPANSION",
            "ledger_entries": 7,
            "ledger_valid": True,
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
        },
        "mids": {"testnet": {"ETH": 100.0}, "mainnet": {"BTC": 100000.0}},
        "mids_at": {"testnet": now_ms, "mainnet": now_ms},
        "ctx": {"testnet": {}, "mainnet": {}},
        "ctx_at": {"testnet": now_ms, "mainnet": now_ms},
        "top": ["BTC"],
        "movers24": {"up": [], "down": [], "of": 0},
        "accounts": {
            "testnet": {
                "ok": True,
                "venue": "Hyperliquid testnet",
                "read_ms": now_ms - 1000,
                "equity": 9800.0,
                "equity_live": 9500.0,
                "pnl": 100.0,
                "pnl_live": -200.0,
                "day": 10.0,
                "day_live": -290.0,
                "upnl": 0.0,
                "upnl_live": -300.0,
                "positions": [],
                "fills": [],
            },
            "mainnet": {"ok": False, "error": "not connected yet"},
        },
        "alerts": [],
        "loops": [],
        "heart": {},
        "clock": {},
        "errors": {},
        "streams": 1,
    }
    (tmp_path / "h.js").write_text(LIVE_V19_HARNESS, encoding="utf-8")
    (tmp_path / "in.json").write_text(json.dumps({"preview": True, "snap": snap}), encoding="utf-8")
    r = subprocess.run(
        [node, str(tmp_path / "h.js"), str(V2 / "live.js"), str(tmp_path / "in.json")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    # Investor preview appends view_as=viewer and sends X-APEX-View-As: viewer
    assert out["calls"][0]["url"] == "/api/stream?view_as=viewer"
    assert out["calls"][0]["headers"].get("X-APEX-View-As") == "viewer"
    assert out["calls"][0]["headers"].get("X-APEX-Token") == "tok"

    # Drawdown KPI binding works live (peak=10000, equity_live=9500 -> 5.0%)
    assert out["kpis"]["drawdown"] == "5.0%"
    # Grand Main live data-live cells update cleanly
    assert out["kpis"]["gm_nav"] == "$414,542"
    assert out["kpis"]["gm_gross"] == "3.64x"
    assert out["kpis"]["gm_regime"] == "TREND_EXPANSION"
    assert out["kpis"]["gm_tick"].startswith("Tick #7")

    # apex:stream CustomEvent dispatched with mode, at, grand_main
    ev = [e for e in out["dispatched"] if e["type"] == "apex:stream"]
    assert len(ev) == 1
    assert ev[0]["detail"]["mode"] == "stream"
    assert ev[0]["detail"]["at"] == now_ms
    assert ev[0]["detail"]["grand_main"]["regime"] == "TREND_EXPANSION"


# ------------------------------------------------------------------------------------------------ 5. controls.py job
def test_controls_grand_main_shadow_tick_job_safe_paper_only(root, monkeypatch):
    assert "grand_main_shadow_tick" in C.JOBS
    spec = C.JOBS["grand_main_shadow_tick"]
    assert spec["level"] == C.SAFE
    assert spec["desc"] == "Run one realistic paper-only forward tick of the Wave 20 Grand Super-Stack (zero live orders)"
    assert "grand_main_shadow_tick" not in C.HEAVY_JOBS
    cmd = spec["cmd"]()
    assert cmd[1:] == ["-B", "-m", "apex.fund.grand_main_live_shadow", "--root", str(D.ROOT)]

    # Verify job env strips signing secrets
    monkeypatch.setenv("HL_MAINNET_AGENT_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("HL_TESTNET_KEY", "0x" + "22" * 32)
    env = C._job_env()
    assert "HL_MAINNET_AGENT_KEY" not in env and "HL_TESTNET_KEY" not in env

    # Run via existing job.run on isolated tmp_path (DISABLED_OFF_BY_DEFAULT -> exits 0, zero orders, invalidates A2._cache)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    A2._cache["cockpit:sentinel"] = (time.time(), {"stale": True})
    res = C.execute("job.run", {"target": "grand_main_shadow_tick"})
    assert res["ok"] is True and res["level"] == C.SAFE
    proc = C._RUNNING["grand_main_shadow_tick"]
    rc = proc.wait(timeout=30)
    log_path = root / res["result"]["log"]
    assert rc == 0, log_path.read_text(encoding="utf-8", errors="replace")

    deadline = time.monotonic() + 5.0
    while "cockpit:sentinel" in A2._cache and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "cockpit:sentinel" not in A2._cache

    # Re-verify job log shows strictly paper-only disabled response and zero live orders
    log_json = json.loads(log_path.read_text(encoding="utf-8"))
    assert log_json["status"] == "DISABLED_OFF_BY_DEFAULT"
    assert log_json["live_order_capable"] is False
    assert log_json["wrote_files"] is False


# ------------------------------------------------------------------------------------------------ 6. grand_main_live_shadow --if-due
def test_grand_main_live_shadow_if_due_skips_when_recent_and_runs_when_due(tmp_path, capsys):
    now = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)

    base_p = gm.build_grand_fixture_panel(n_days=140, seed=29)
    end_d = date(2026, 11, 22)
    fresh_dates = tuple((end_d - timedelta(days=139 - i)).isoformat() for i in range(140))
    panel = gm.GrandMarketPanel(
        dates=fresh_dates,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label=base_p.source_label,
        engines_loaded=base_p.engines_loaded,
    )

    # Off-by-default & live=True refusal hold even with if_due=True
    with pytest.raises(PermissionError):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, if_due=True, live=True)
    r_off = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, if_due=True)
    assert r_off["status"] == "DISABLED_OFF_BY_DEFAULT" and r_off["wrote_files"] is False

    # Enable gate and seed fresh live market data older than tick time
    gate.write_text("enabled\n", encoding="utf-8")
    _seed_fresh_live_dirs(tmp_path, now - 3600.0, bar_iso="2026-11-23T08:00:00Z")

    # Tick 1 writes snapshot + ledger entry 1
    r1 = shadow.run_grand_main_forward_tick(
        tmp_path, panel=panel, now_ts=now, allow_fixture_write=True, if_due=True, min_interval_min=55.0
    )
    assert r1["status"] == "FIXTURE_TEST_TICK" and r1["wrote_files"] is True
    assert r1["ledger_verification"]["entries"] == 1

    # Tick 2 only 10 min later with unchanged market data -> SKIPPED_NOT_DUE
    r2 = shadow.run_grand_main_forward_tick(
        tmp_path, panel=panel, now_ts=now + 600.0, allow_fixture_write=True, if_due=True, min_interval_min=55.0
    )
    assert r2["status"] == "SKIPPED_NOT_DUE"
    assert r2["skipped_not_due"] is True
    assert r2["wrote_files"] is False
    assert r2["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert r2["live_order_capable"] is False
    lp = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl"
    assert shadow.verify_forward_shadow_ledger(lp)["entries"] == 1

    # Market data advances (funding file updated after Tick 1) -> DOES NOT skip!
    _seed_fresh_live_dirs(tmp_path, now + 300.0, bar_iso="2026-11-23T08:00:00Z")
    r3 = shadow.run_grand_main_forward_tick(
        tmp_path, panel=panel, now_ts=now + 600.0, allow_fixture_write=True, if_due=True, min_interval_min=55.0
    )
    assert r3["status"] == "FIXTURE_TEST_TICK" and r3["wrote_files"] is True
    assert r3["ledger_verification"]["entries"] == 2

    # Interval elapsed (60 min >= 55 min) even with unchanged market data -> DOES NOT skip!
    r4 = shadow.run_grand_main_forward_tick(
        tmp_path, panel=panel, now_ts=now + 600.0 + 3600.0, allow_fixture_write=True, if_due=True, min_interval_min=55.0
    )
    assert r4["status"] == "FIXTURE_TEST_TICK" and r4["wrote_files"] is True
    assert r4["ledger_verification"]["entries"] == 3

    # CLI --if-due skips cleanly on wall-clock recent snapshot when on-disk market data is older
    cli_root = tmp_path / "cli_case"
    now_wall = time.time()
    recent_iso = datetime.fromtimestamp(now_wall - 120.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_grand_main_state(cli_root, as_of_utc=recent_iso)
    _seed_fresh_live_dirs(cli_root, now_wall - 1800.0)
    rc = shadow.main(["--root", str(cli_root), "--if-due", "--min-interval-min", "55"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "SKIPPED_NOT_DUE"
    assert cli_out["skipped_not_due"] is True
    assert cli_out["wrote_files"] is False
    assert cli_out["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert cli_out["live_order_capable"] is False
