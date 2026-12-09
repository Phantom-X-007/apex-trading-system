"""Wave 61 Control Center Wave 60 live stack status panel (Pure Lane A).

PR-A3 (v26.3.0) added the read-only panel at Capital > Go live, one card per Wave 60 live component. A14 (v26.10.2 /
apex-shell-v26-10-2) wires each card to its dedicated read-only endpoint (GET /api/live/*, Wave 61 B8 #530/#531): every answer carries
status OK|UNKNOWN, a reason and age_s. Rules verified here:
  * OK -> LIVE FEED from the dedicated endpoint, labelled with the endpoint and the source's age (relay_fanout: the newest record's
    age_s, never board_age_s).
  * UNKNOWN because the source does not exist yet (MISSING, NO_FANOUT_YET, ...) -> the old partial feed (/api/kill_status or the
    overview) where the card had one, labelled PARTIAL with both feeds named, never green.
  * Any other UNKNOWN, a 403, a network error or a bad payload -> NO FEED / UNKNOWN with the reason and the age, never green.
  * Viewer mode renders without owner_detail and never reads it; the panel never fetches, POSTs or holds a control.
Checks:
  1. Version/SW lockstep, `node --check`, CSP 'self' invariants, the seven feeds on the Go live page only, security audit 7/7, Lane A.
  2. Node VM per card: OK / UNKNOWN / 403 / network error / viewer payload, plus fail-closed edge cases.
  3. app.js helpers in a Node VM: error backoff (15 s doubling to 120 s, /api/live/* only) and the feed hand-over (failed, cached reads).
  4. Strict HTML escaping of every dynamic field, and the APEX TERMINAL firewall.
  5. Headless Chromium at 1440, 390 and 360 behind CSP 'self' with fake endpoints, owner (all feeds answering; then 403 + network
     failure) and viewer: 0px overflow, zero console/page/CSP errors.
"""
from __future__ import annotations

import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from apex import security_audit as SA
from apex.app import version as V
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
WAR_ROOM_JS = V2 / "war_room_viz.js"
APP_JS = V2 / "app.js"
APP_CSS = V2 / "app.css"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "object-src 'none'; form-action 'self'"
)
CARD_IDS = ["mt5_bridge", "stage5_7", "fleet_reconcile", "ws_health", "carry_fade", "relay_fanout", "rust_kernels"]
ENDPOINTS = {"mt5_bridge": "/api/live/mt5_bridge", "stage5_7": "/api/live/stage5_7", "fleet_reconcile": "/api/live/fleet_reconcile",
             "ws_health": "/api/live/ws_health", "carry_fade": "/api/live/carry_runner", "relay_fanout": "/api/live/relay_fanout",
             "rust_kernels": "/api/live/kernels"}
XSS = '<img src=x onerror="alert(1)">'


def _env(feed: str, status: str, reason: str, *, age_s: float | None, stale_after_s: float, source: str, **fields: Any) -> dict[str, Any]:
    """The envelope apex/live/live_status_feeds.envelope() answers with."""
    out = {"schema": "apex.live.status_feed.v1", "feed": feed, "status": status, "reason": reason, "as_of_utc": "2026-12-04T09:00:00Z",
           "age_s": age_s, "stale_after_s": stale_after_s, "source": source}
    out.update(fields)
    return out


def _ok_payloads() -> dict[str, dict[str, Any]]:
    """Server-shaped OK answers (owner view: owner_detail present)."""
    return {
        "mt5_bridge": _env("mt5_bridge", "OK", "OK", age_s=1.2, stale_after_s=5.0, source="heartbeat.json", connected=True, deadman_ok=True,
                           deadman_tripped=False, last_heartbeat_age_s=1.2, ea_global_halt=False, openings_blocked=False, armed=None,
                           armed_source="APEX_MT5_LIVE_BRIDGE_ARMED in the bridge process", halt=False, flatten=False,
                           owner_detail={"trade_mode": "hedging", "margin_mode": "retail", "equity": "1000.00", "open_positions": 2}),
        "stage5_7": _env("stage5_7", "OK", "OK", age_s=3.0, stale_after_s=30.0, source="stage5_7_status.json",
                         rails=[{"rail": "DERIBIT_OPTIONS_VOL_SURFACE", "state": "DISARMED", "armed": False, "halted": False, "reconcile_required": False},
                                {"rail": "PREDICTION_MARKETS_WEATHER", "state": "HALTED", "armed": False, "halted": True, "reconcile_required": True}],
                         not_reporting=["DEFI_YIELD_ACTIVE_CLMM_LP"], owner_detail={"x": {"last_receipt": {"status": "X"}}}),
        "fleet_reconcile": _env("fleet_reconcile", "OK", "OK", age_s=120.0, stale_after_s=3600.0, source="fleet_reconcile_receipt.json",
                                pass_kind="BOOT", at_utc="2026-12-04T08:58:00Z", verdict="HALT_RAILS", findings_total=3,
                                findings=[{"code": "FOREIGN_ORDER", "rail": "hl"}, {"code": "ORPHAN_PROTECTIVE_KEPT", "rail": "hl"},
                                          {"code": "UNWIND_SKIPPED", "rail": "bn"}], breaker={"tripped": True, "trips": 1}, global_halt=False,
                                rails_halted=["hl"], rails_cleared=[], owner_detail={"receipt_sha256": "ab" * 32}),
        "ws_health": _env("ws_health", "OK", "OK", age_s=2.0, stale_after_s=30.0, source="ws_health.json",
                          venues={"binance": {"connected": True, "stale": False, "connections": 2, "connections_up": 2, "gapped_streams": 1,
                                              "control_errors": 0, "resyncs": 3},
                                  "okx": {"connected": False, "stale": True, "connections": 1, "connections_up": 0, "gapped_streams": 0,
                                          "control_errors": 2, "resyncs": 0}},
                          unused_venues=["bybit"], snapshot_now_ms=1),
        "carry_fade": _env("carry_runner", "OK", "OK", age_s=8.0, stale_after_s=120.0, source="carry_live_status.json", mode="PAPER_SHADOW",
                           offline=True, netting_disabled=True, hype_leg_held=False, armed=False, reduce_only=False, halt=False, flatten=False,
                           global_halt=False, passes=41, owner_detail={"blockers": ["NO_KEYS"], "refused": []}),
        "relay_fanout": _env("relay_fanout", "OK", "OK", age_s=42.0, stale_after_s=600.0, source="relay_fanout.json", board_age_s=1.0,
                             family="EvmPrivateRelayTransport:ethereum",
                             builders=[{"builder": "flashbots", "status": "ACCEPTED", "transport_status": "OK", "code": "OK", "latency_ms": "12.5", "completion_rank": 1},
                                       {"builder": "titan", "status": "TIMEOUT", "transport_status": "TIMEOUT", "code": "T", "latency_ms": None, "completion_rank": None}],
                             families={}, owner_detail={"EvmPrivateRelayTransport:ethereum": {"bundle_id": "0xabc", "hosts": {}}}),
        "rust_kernels": _env("kernels", "OK", "OK", age_s=4.0, stale_after_s=30.0, source="core_bridge",
                             kernels={"atom_oev_nash_bid_and_felix_batch": "native", "stage5_vol_surface": "native"}, rebuild_needed=False,
                             rust_built=True, twin_kernels=[], wheel_older_than_source=False),
    }


def _unknown_payloads() -> dict[str, dict[str, Any]]:
    """Server-shaped UNKNOWN answers for a source that has not been written yet (what this PC answers today for most cards)."""
    return {
        "mt5_bridge": _env("mt5_bridge", "UNKNOWN", "HEARTBEAT_MISSING", age_s=None, stale_after_s=5.0, source="heartbeat.json", connected=None,
                           deadman_ok=False, deadman_tripped=True, last_heartbeat_age_s=None, openings_blocked=True, armed=None, halt=False, flatten=False),
        "stage5_7": _env("stage5_7", "UNKNOWN", "MISSING", age_s=None, stale_after_s=30.0, source="stage5_7_status.json"),
        "fleet_reconcile": _env("fleet_reconcile", "UNKNOWN", "MISSING", age_s=None, stale_after_s=3600.0, source="fleet_reconcile_receipt.json"),
        "ws_health": _env("ws_health", "UNKNOWN", "ALL_VENUES_STALE", age_s=4.0, stale_after_s=30.0, source="ws_health.json",
                          stale_venues=["binance", "okx"], unused_venues=["bybit"]),
        "carry_fade": _env("carry_runner", "UNKNOWN", "MISSING", age_s=None, stale_after_s=120.0, source="carry_live_status.json"),
        "relay_fanout": _env("relay_fanout", "UNKNOWN", "NO_FANOUT_YET", age_s=1.0, stale_after_s=30.0, source="relay_fanout.json"),
        "rust_kernels": _env("kernels", "UNKNOWN", "KERNEL_REPORT_FAILED:ImportError", age_s=0.0, stale_after_s=30.0, source="core_bridge"),
    }


def _viewer(p: dict[str, Any]) -> dict[str, Any]:
    """What server.for_viewer hands a view-only link: owner_detail dropped."""
    return {k: v for k, v in p.items() if k != "owner_detail"}


def _kill_status(*, armed: bool = False, halt: bool = False, pending: int = 0, corrupt: int = 0) -> dict[str, Any]:
    return {
        "as_of_utc": "2026-12-04T09:00:00Z",
        "mainnet": {"armed": armed, "halt": {"active": halt}, "flatten": {"active": False}},
        "carry_exec": {"state": "disarmed", "armed": False, "halt_active": False, "flatten_active": False, "fail_closed_unknown": False},
        "stage1_runtime": {"available": True, "summary": {"pending_journal_total": pending, "pending_journal_corrupt": corrupt, "unknown_count": 0}},
        "unified": {"overall_severity": "ok", "global_halt_active": False, "unknown_targets": []},
    }


def _intel_summary() -> dict[str, Any]:
    return {
        "solana_speed_stack": {"relay_p50_ms": 4.2, "relay_p95_ms": 9.8, "relay_p99_ms": 14.1},
        "fleet_live_audit": {"rust_hot_path": {"rust_built": False, "total_kernels_count": 3,
                                               "kernels": {"meme_shield": "python", "jito_ev": "python", "hl_alo": "python"}}},
    }


def _feeds(payloads: dict[str, Any], read_age_s: float = 5.0) -> dict[str, Any]:
    return {k: {"body": v, "read_age_s": read_age_s} for k, v in payloads.items()}


def _base(**extra: Any) -> dict[str, Any]:
    return {"kill_status": _kill_status(), "mainnet": {"armed": False}, "intel_summary": _intel_summary(), **extra}


def _run_node(script: str, payload: Any = None, *, arg: Path = WAR_ROOM_JS) -> Any:
    res = subprocess.run([NODE, "-e", script, str(arg)], input=json.dumps(payload) if payload is not None else "",
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"Node VM failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout)


NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
const sandbox = { console };
sandbox.window = sandbox; sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), sandbox, { filename: "war_room_viz.js" });
const W = sandbox.ApexWarRoom;
const out = {};
for (const [k, v] of Object.entries(data.cases || {})) {
  const m = W.normalizeLiveStack(v.sources, v.opts || {});
  out[k] = { html: W.renderLiveStackStatus(v.sources, v.opts || {}), model: JSON.parse(JSON.stringify(m)) };
}
process.stdout.write(JSON.stringify(out));
"""


def _cards(model: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["rail"]["id"]: c for c in model["cards"]}


def _card_html(html: str, card_id: str) -> str:
    start = html.index(f'data-live-stack-card="{card_id}"')
    end = html.find("</article>", start)
    return html[start:end]


def _never_green_unless_ok(model: dict[str, Any]) -> None:
    for c in model["cards"]:
        if c["feed"]["kind"] != "OK":
            assert c["tone"] != "ok", f"{c['rail']['id']} is green without an OK dedicated feed: {c}"
            assert c["wiring"] != "LIVE", c


# ------------------------------------------------------------------ 1. Lockstep, syntax, CSP, the seven feeds, audit, lane
def test_wave61_version_shell_syntax_csp_audit_and_lane_a():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert 'const SHELL = "apex-shell-v26-10-2";' in SW_JS.read_text(encoding="utf-8")
    assert NODE is not None, "Node.js is required for JS syntax verification"
    for js in (SW_JS, WAR_ROOM_JS, APP_JS):
        r = subprocess.run([NODE, "--check", str(js)], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"node --check failed on {js.name}: {r.stderr}"
    for path in (WAR_ROOM_JS, APP_CSS):
        txt = path.read_text(encoding="utf-8")
        assert "http://" not in txt.lower() and "https://" not in txt.lower()
        assert "eval(" not in txt and "new Function" not in txt
        assert not re.search(r"\bon[a-z]+\s*=", txt, re.IGNORECASE), f"inline handler in {path.name}"
        assert "\r" not in txt
    app = APP_JS.read_text(encoding="utf-8")
    assert "function liveStackHtml()" in app and "renderLiveStackStatus" in app
    assert ('R.tab === "golive" ? [["/api/overview"], ["/api/mainnet"], ["/api/kill_status"], ["/api/strategies"], ["/api/apex2"], '
            '["/api/mainnet/liquidity"]].concat(liveStackNeeds())') in app
    assert "exp + liveStackHtml() + preAccountDualMeterHtml() + goliveHtml()" in app
    assert 'mnemonic: "LIVESTACK"' in app
    # Exactly the seven served GET routes, read on the Go live page only (liveStackNeeds), never in the licensed edition.
    assert sorted(set(re.findall(r'"(/api/live/[a-z0-9_]+)"', app))) == sorted(ENDPOINTS.values())
    assert app.count("liveStackNeeds()") == 2
    assert 'function liveStackNeeds() { return UI.edition === "terminal" || wireIsTerminal() ? [] :' in app
    assert "live_feeds: liveStackFeeds() }, { theme: UI.themeId, edition: UI.edition, viewer: VIEWER }" in app
    # A live status answer is never kept in the browser (a kept copy could show an old OK).
    never_kept = re.search(r"const NEVER_KEPT = (/.+?/);", app).group(1)
    assert "live\\/[a-z0-9_]+" in never_kept
    wr = WAR_ROOM_JS.read_text(encoding="utf-8")
    block = wr[wr.index("7d. Wave 61"):wr.index("8. Public Export")]
    assert "fetch(" not in block and "XMLHttpRequest" not in block and "/api/control" not in block and "post(" not in block
    assert "owner_detail" in block and "viewer ? null : _lsObj(feed.body.owner_detail)" in block
    assert ".board_age_s" not in block and '"board_age_s"' not in block, "the relay card must not show board_age_s"
    # Every live server route the panel reads is a served, viewer-safe GET route.
    assert set(ENDPOINTS.values()) <= set(SA.VIEWER_SAFE_API_ROUTES)

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True and audit["critical_violations"] == [] and len(audit["checks"]) == 7, audit
    lg = LG.evaluate_paths(["apex/app/static/v2/war_room_viz.js", "apex/app/static/v2/app.js", "apex/app/static/v2/app.css",
                            "apex/app/static/sw.js", "apex/app/version.py", "tests/test_wave61_live_stack_status_panel.py"])
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_A" and lg["lane_b_files"] == [], lg


# ------------------------------------------------------------------ 2. Node VM: every card OK / UNKNOWN / 403 / network / viewer
@needs_node
def test_live_stack_cards_ok_unknown_forbidden_network_and_viewer_node_vm():
    ok, unk = _ok_payloads(), _unknown_payloads()
    out = _run_node(NODE_HARNESS, {"cases": {
        "ok": {"sources": _base(live_feeds=_feeds(ok))},
        "unknown": {"sources": _base(live_feeds=_feeds(unk))},
        "unknown_no_fallback_feeds": {"sources": {"kill_status": None, "live_feeds": _feeds(unk)}},
        "forbidden": {"sources": _base(live_feeds={k: {"err": "HTTP 403"} for k in CARD_IDS})},
        "network": {"sources": _base(live_feeds={k: {"err": "network error: Failed to fetch"} for k in CARD_IDS})},
        "viewer": {"sources": _base(live_feeds=_feeds({k: _viewer(v) for k, v in ok.items()})), "opts": {"viewer": True}},
        "viewer_leak": {"sources": _base(live_feeds=_feeds(ok)), "opts": {"viewer": True}},
        "reading": {"sources": _base(live_feeds={})},
    }})

    # --- OK: every card LIVE from its own endpoint, with its source age
    m = out["ok"]["model"]
    cards = _cards(m)
    assert [c["rail"]["id"] for c in m["cards"]] == CARD_IDS
    assert m["tally"] == {"LIVE": 7, "PARTIAL": 0, "NO_FEED": 0} and m["notLive"] == []
    for cid, c in cards.items():
        assert c["wiring"] == "LIVE" and c["sourceKind"] == "dedicated" and c["sourceLabel"] == ENDPOINTS[cid], c
        assert c["rail"]["endpoint"] == ENDPOINTS[cid]
    assert cards["mt5_bridge"]["state"] == "EA CONNECTED" and cards["mt5_bridge"]["tone"] == "info", "arming unknown: never green"
    assert ["Armed", "unknown (bridge process env)", "warn"] in cards["mt5_bridge"]["rows"]
    assert cards["stage5_7"]["tone"] == "bad" and ["1 RECONCILE_REQUIRED", "bad"] in cards["stage5_7"]["flags"]
    assert ["1 RAIL NOT REPORTING", "warn"] in cards["stage5_7"]["flags"]
    rf = [f[0] for f in cards["fleet_reconcile"]["flags"]]
    assert rf[0] == "SLIPPAGE BREAKER TRIPPED" and {"FOREIGN_ORDER ×1", "ORPHAN_PROTECTIVE_KEPT ×1", "UNWIND_SKIPPED ×1"} <= set(rf)
    assert cards["fleet_reconcile"]["state"] == "RAIL HALT" and ["Rails halted", "hl", "bad"] in cards["fleet_reconcile"]["rows"]
    assert ["Source age", "2 min ago", ""] in cards["fleet_reconcile"]["rows"]
    assert cards["ws_health"]["state"] == "DEGRADED" and cards["ws_health"]["tone"] == "bad"
    assert {"1 VENUE DOWN/STALE", "1 GAPPED STREAMS", "2 CONTROL ERRORS"} <= {f[0] for f in cards["ws_health"]["flags"]}
    assert ["Never connected", "1 venue", ""] in cards["ws_health"]["rows"]
    assert cards["carry_fade"]["state"] == "PAPER_SHADOW" and cards["carry_fade"]["tone"] == "ok"
    assert ["NETTING_DISABLED", "info"] in cards["carry_fade"]["flags"] and ["HYPE spot leg", "not held", ""] in cards["carry_fade"]["rows"]
    rel = cards["relay_fanout"]
    assert rel["state"] == "1 NOT ACCEPTED" and ["flashbots", "ACCEPTED · 12.5 ms", "ok"] in rel["rows"]
    assert ["Last fanout record", "42 s ago", ""] in rel["rows"], "relay shows the newest record's age_s"
    assert not any(r[1] == "1 s ago" for r in rel["rows"]), "board_age_s (the heartbeat) is not the record age"
    assert cards["rust_kernels"]["state"] == "NATIVE" and cards["rust_kernels"]["tone"] == "ok"
    h = out["ok"]["html"]
    assert h.count('data-live-stack-source="dedicated"') == 7 and h.count('data-live-stack-feed="OK"') == 7
    assert "7 live · 0 partial · 0 no feed" in h and "Needs Lane B" not in h
    assert "record 42 s ago" in _card_html(h, "relay_fanout") and "1 s ago" not in _card_html(h, "relay_fanout")
    assert "<code>/api/live/carry_runner</code> OK · source 8 s ago" in _card_html(h, "carry_fade")
    # owner: a little owner_detail, escaped
    assert h.count('data-live-stack-owner="1"') == 3
    assert "Trade mode" in _card_html(h, "mt5_bridge") and "Open positions" in _card_html(h, "mt5_bridge")
    assert "Receipt seal" in _card_html(h, "fleet_reconcile") and "abababababab…" in _card_html(h, "fleet_reconcile")
    assert "Blockers" in _card_html(h, "carry_fade")

    # --- UNKNOWN: no-source reasons fall back (PARTIAL, never green); others are NO FEED with reason and age
    m = out["unknown"]["model"]
    cards = _cards(m)
    _never_green_unless_ok(m)
    assert m["tally"] == {"LIVE": 0, "PARTIAL": 3, "NO_FEED": 4}
    assert {k for k, c in cards.items() if c["wiring"] == "PARTIAL"} == {"fleet_reconcile", "carry_fade", "relay_fanout"}
    for cid in ("fleet_reconcile", "carry_fade", "relay_fanout"):
        c = cards[cid]
        assert c["sourceKind"] == "fallback" and c["feed"]["kind"] == "UNKNOWN" and c["feed"]["noSource"] is True
        assert c["flags"][0][0].startswith("DEDICATED FEED UNKNOWN · ")
    assert cards["fleet_reconcile"]["sourceLabel"] == "/api/kill_status" and cards["fleet_reconcile"]["state"] == "NO PENDING"
    assert cards["fleet_reconcile"]["tone"] == "info", "a partial fallback is capped below green"
    assert cards["carry_fade"]["sourceLabel"] == "/api/kill_status" and cards["carry_fade"]["state"] == "DISARMED" and cards["carry_fade"]["tone"] == "info"
    assert cards["relay_fanout"]["sourceLabel"] == "/api/overview" and cards["relay_fanout"]["state"] == "AGGREGATE ONLY"
    k = cards["rust_kernels"]
    assert k["wiring"] == "NO_FEED" and k["state"] == "UNKNOWN" and k["tone"] == "warn", "a failed kernel report never falls back"
    assert ["Reason", "KERNEL_REPORT_FAILED:ImportError", "warn"] in k["rows"]
    mt = cards["mt5_bridge"]
    assert mt["wiring"] == "NO_FEED" and mt["state"] == "UNKNOWN" and mt["tone"] == "" and ["Reason", "HEARTBEAT_MISSING", ""] in mt["rows"]
    assert ["DEADMAN TRIPPED · OPENINGS REFUSED", "warn"] in mt["flags"] and ["Source age", "–", ""] in mt["rows"]
    ws = cards["ws_health"]
    assert ws["state"] == "UNKNOWN" and ws["tone"] == "warn" and ["Reason", "ALL_VENUES_STALE", "warn"] in ws["rows"]
    assert ["Stale venues", "binance, okx", "warn"] in ws["rows"] and ["Source age", "4 s ago", ""] in ws["rows"]
    assert cards["stage5_7"]["state"] == "UNKNOWN" and ["Reason", "MISSING", ""] in cards["stage5_7"]["rows"]
    hu = out["unknown"]["html"]
    assert hu.count('data-live-stack-source="fallback"') == 3 and hu.count('data-live-stack-source="none"') == 4
    assert "<code>/api/kill_status</code> (partial)" in _card_html(hu, "carry_fade")
    assert "<code>/api/live/carry_runner</code> UNKNOWN · MISSING" in _card_html(hu, "carry_fade")
    assert "0 live · 3 partial · 4 no feed" in hu
    # Without the fallback feeds every UNKNOWN card is NO FEED.
    nf = out["unknown_no_fallback_feeds"]["model"]
    assert nf["tally"] == {"LIVE": 0, "PARTIAL": 0, "NO_FEED": 7}
    _never_green_unless_ok(nf)

    # --- 403 and network errors: NO FEED with the reason, never a fallback, never green
    for case, reason, detail in (("forbidden", "FORBIDDEN", "HTTP 403"), ("network", "NETWORK_ERROR", "network error: Failed to fetch")):
        m = out[case]["model"]
        _never_green_unless_ok(m)
        assert m["tally"] == {"LIVE": 0, "PARTIAL": 0, "NO_FEED": 7}, case
        for c in m["cards"]:
            assert c["state"] == "NO FEED" and c["tone"] == "warn" and c["feed"]["kind"] == "ERROR" and c["feed"]["reason"] == reason
            assert ["Reason", f"{reason} · {detail}", "warn"] in c["rows"]
        assert out[case]["html"].count(f'data-live-stack-reason="{reason}"') == 7

    # --- viewer: same cards, no owner rows, owner_detail never read even if present
    for case in ("viewer", "viewer_leak"):
        m = out[case]["model"]
        assert m["viewer"] is True and m["tally"] == {"LIVE": 7, "PARTIAL": 0, "NO_FEED": 0}
        assert all(c["ownerRows"] == [] for c in m["cards"])
        hv = out[case]["html"]
        assert "data-live-stack-owner" not in hv and "Trade mode" not in hv and "Receipt seal" not in hv and "Blockers" not in hv
        assert 'data-live-stack-viewer="true"' in hv and "abababab" not in hv

    # --- not read yet: READING, never green
    r = out["reading"]["model"]
    assert all(c["state"] == "READING…" and c["tone"] == "" for c in r["cards"])
    _never_green_unless_ok(r)


@needs_node
def test_live_stack_fail_closed_edge_cases_node_vm():
    ok, unk = _ok_payloads(), _unknown_payloads()
    no_status = {k: {kk: vv for kk, vv in v.items() if kk not in ("status", "reason")} for k, v in ok.items()}
    stale_ok = dict(ok["carry_fade"], age_s=500.0)
    fleet_stale = _env("fleet_reconcile", "UNKNOWN", "RECEIPT_STALE", age_s=7200.0, stale_after_s=3600.0, source="fleet_reconcile_receipt.json",
                       last_at_utc="2026-12-04T07:00:00Z")
    relay_stale = _env("relay_fanout", "UNKNOWN", "FANOUT_RECORD_STALE", age_s=900.0, stale_after_s=600.0, source="relay_fanout.json",
                       board_age_s=2.0, family="EvmPrivateRelayTransport:ethereum", families={})
    carry_stale = _env("carry_runner", "UNKNOWN", "STALE", age_s=400.0, stale_after_s=120.0, source="carry_live_status.json")
    out = _run_node(NODE_HARNESS, {"cases": {
        "no_status": {"sources": _base(live_feeds=_feeds(no_status))},
        "bare_legacy": {"sources": _base(**no_status)},
        "stale_ok": {"sources": _base(live_feeds=_feeds({"carry_fade": stale_ok}))},
        "read_stale": {"sources": _base(live_feeds=_feeds(ok, read_age_s=400.0))},
        "bad_body": {"sources": _base(live_feeds={k: {"body": "oops"} for k in CARD_IDS})},
        "stale_sources": {"sources": _base(live_feeds=_feeds({"fleet_reconcile": fleet_stale, "relay_fanout": relay_stale, "carry_fade": carry_stale}))},
        "mixed_err_kinds": {"sources": _base(live_feeds={"mt5_bridge": {"err": "HTTP 500"}, "stage5_7": {"err": "view-only link"},
                                                          "ws_health": {"err": "HTTP 401"}, "carry_fade": {"err": "boom"}})},
        "unknown_halting_mt5": {"sources": _base(live_feeds=_feeds({"mt5_bridge": dict(unk["mt5_bridge"], halt=True)}))},
    }})
    for case in out:
        _never_green_unless_ok(out[case]["model"])
    # A payload without status OK is never read as a live feed (the pre-B8 shape no longer turns green).
    for case in ("no_status", "bare_legacy"):
        for c in out[case]["model"]["cards"]:
            assert c["wiring"] != "LIVE" and c["feed"]["reason"] == "NO_STATUS", (case, c)
    c = _cards(out["stale_ok"]["model"])["carry_fade"]
    assert c["wiring"] == "NO_FEED" and c["feed"]["reason"] == "STALE"
    for c in out["read_stale"]["model"]["cards"]:
        assert c["wiring"] == "NO_FEED" and c["feed"]["reason"] == "READ_STALE"
    for c in out["bad_body"]["model"]["cards"]:
        assert c["state"] == "NO FEED" and c["feed"]["reason"] == "BAD_PAYLOAD"
    st = _cards(out["stale_sources"]["model"])
    # A stale source never falls back to the partial feed: the reason and age are shown.
    assert st["fleet_reconcile"]["wiring"] == "NO_FEED" and ["Last receipt", "2026-12-04T07:00:00Z", ""] in st["fleet_reconcile"]["rows"]
    assert ["Source age", "2.0 h ago", "warn"] in st["fleet_reconcile"]["rows"]
    assert st["relay_fanout"]["wiring"] == "NO_FEED" and ["Last fanout record", "15 min ago", "warn"] in st["relay_fanout"]["rows"]
    assert not any(r[1] == "2 s ago" for r in st["relay_fanout"]["rows"])
    assert "record 15 min ago" in _card_html(out["stale_sources"]["html"], "relay_fanout")
    assert st["carry_fade"]["wiring"] == "NO_FEED" and ["Reason", "STALE", "warn"] in st["carry_fade"]["rows"]
    mk = _cards(out["mixed_err_kinds"]["model"])
    assert mk["mt5_bridge"]["feed"]["reason"] == "HTTP_ERROR" and mk["stage5_7"]["feed"]["reason"] == "FORBIDDEN"
    assert mk["ws_health"]["feed"]["reason"] == "UNAUTHORIZED" and mk["carry_fade"]["feed"]["reason"] == "READ_ERROR"
    assert ["BRIDGE GLOBAL_HALT", "bad"] in _cards(out["unknown_halting_mt5"]["model"])["mt5_bridge"]["flags"]


# ------------------------------------------------------------------ 3. app.js helpers: backoff and the feed hand-over
APP_HELPERS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const grab = (re) => { const m = src.match(re); if (!m) throw new Error("missing " + re); return m[0]; };
const code = [
  grab(/function errCooldown\(path, d\) \{[\s\S]*?\n\}/),
  grab(/const LIVE_STACK_FEEDS = \[[\s\S]*?\]\];/),
  grab(/function liveStackErr\(msg\) \{[^\n]*\}/),
  grab(/function liveStackFeeds\(\) \{[\s\S]*?\n\}/),
].join("\n");
const DATA = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
const M = (p) => DATA[p] || {};
const fn = new (require("vm").Script)(code + "\n;({ errCooldown, liveStackFeeds, LIVE_STACK_FEEDS })");
const ctx = require("vm").createContext({ M, Date: { now: () => 1000000 }, Math, String });
const H = fn.runInContext(ctx);
const cd = {};
for (const n of [0, 1, 2, 3, 4, 5, 9]) cd[n] = H.errCooldown("/api/live/kernels", { errN: n });
process.stdout.write(JSON.stringify({ cd, other: H.errCooldown("/api/overview", { errN: 6 }), feeds: H.liveStackFeeds(), paths: H.LIVE_STACK_FEEDS }));
"""


@needs_node
def test_app_live_feed_backoff_and_handover_node_vm():
    data = {
        "/api/live/mt5_bridge": {"body": {"status": "OK"}, "at": 990000},                                   # fresh answer
        "/api/live/stage5_7": {"body": {"status": "OK"}, "at": 900000, "err": "HTTP 403", "errAt": 995000},  # newest read failed
        "/api/live/ws_health": {"err": "Failed to fetch", "errAt": 999000, "errN": 3},                       # never answered
        "/api/live/carry_runner": {"body": {"status": "OK"}, "at": 500, "cached": True},                     # a kept copy: never shown
        "/api/live/relay_fanout": {"body": {"status": "OK"}, "at": 999000, "err": "old", "errAt": 100},      # recovered since
    }
    out = _run_node(APP_HELPERS, data, arg=APP_JS)
    assert out["cd"] == {"0": 15000, "1": 15000, "2": 30000, "3": 60000, "4": 120000, "5": 120000, "9": 120000}
    assert out["other"] == 15000, "only the /api/live/* feeds back off"
    assert dict(out["paths"]) == ENDPOINTS
    f = out["feeds"]
    assert f["mt5_bridge"] == {"body": {"status": "OK"}, "read_age_s": 10}
    assert f["stage5_7"] == {"err": "HTTP 403"} and f["ws_health"] == {"err": "network error: Failed to fetch"}
    assert "carry_fade" not in f and "fleet_reconcile" not in f and "rust_kernels" not in f
    assert f["relay_fanout"]["body"] == {"status": "OK"}
    app = APP_JS.read_text(encoding="utf-8")
    assert "errN: ((DATA[k] || {}).errN || 0) + 1" in app
    assert "if (d && d.errAt && Date.now() - d.errAt < errCooldown(path, d)) return;" in app


# ------------------------------------------------------------------ 4. Escaping and the TERMINAL firewall
class _Inspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((k.lower(), v or "") for k, v in attrs)


@needs_node
def test_live_stack_escapes_every_dynamic_field_and_firewalls_terminal_node_vm():
    def ok(feed: str, **f: Any) -> dict[str, Any]:
        return _env(feed, "OK", "OK", age_s=1.0, stale_after_s=600.0, source=XSS, **f)

    evil_ok = {
        "mt5_bridge": ok("mt5_bridge", connected=True, armed=False, last_heartbeat_utc=XSS, owner_detail={"trade_mode": XSS, "open_positions": XSS}),
        "stage5_7": ok("stage5_7", rails=[{"rail": XSS, "state": XSS}], not_reporting=[XSS]),
        "fleet_reconcile": ok("fleet_reconcile", pass_kind=XSS, at_utc=XSS, verdict=XSS, findings=[{"code": XSS}], rails_halted=[XSS],
                              owner_detail={"receipt_sha256": XSS}),
        "ws_health": ok("ws_health", venues={XSS: {"connected": True, "stale": False}}, unused_venues=[XSS]),
        "carry_fade": ok("carry_runner", mode=XSS, armed=False, owner_detail={"blockers": [XSS]}),
        "relay_fanout": ok("relay_fanout", family=XSS, builders=[{"builder": XSS, "status": XSS, "latency_ms": XSS}]),
        "rust_kernels": ok("kernels", kernels={XSS: XSS}),
    }
    evil_unknown = {k: _env(k, "UNKNOWN", XSS, age_s=XSS, stale_after_s=1.0, source=XSS, stale_venues=[XSS], errored=[XSS], family=XSS,
                            last_at_utc=XSS) for k in CARD_IDS}
    ks = {"as_of_utc": XSS, "mainnet": {"armed": False, "halt": {"active": False}, "flatten": {"active": False}},
          "carry_exec": {"state": XSS}, "unified": {"overall_severity": XSS, "global_halt_active": False},
          "stage1_runtime": {"summary": {"pending_journal_total": XSS}}}
    evil_no_source = {k: _env(k, "UNKNOWN", "MISSING", age_s=None, stale_after_s=1.0, source=XSS) for k in CARD_IDS}
    out = _run_node(NODE_HARNESS, {"cases": {
        "ok": {"sources": {"kill_status": ks, "live_feeds": _feeds(evil_ok)}},
        "unknown": {"sources": {"kill_status": ks, "live_feeds": _feeds(evil_unknown)}},
        "fallback": {"sources": {"kill_status": ks, "intel_summary": {"solana_speed_stack": {"relay_p50_ms": XSS}}, "live_feeds": _feeds(evil_no_source)}},
        "errors": {"sources": {"kill_status": ks, "live_feeds": {k: {"err": XSS} for k in CARD_IDS}}},
        "terminal": {"sources": {"kill_status": ks, "live_feeds": _feeds(evil_ok)}, "opts": {"edition": "terminal"}},
    }})
    for case in ("ok", "unknown", "fallback", "errors"):
        html = out[case]["html"]
        assert "<img" not in html and "<script" not in html.lower(), case
        p = _Inspector()
        p.feed(html)
        assert "img" not in p.tags and "script" not in p.tags, case
        assert not [k for k, _ in p.attrs if k.startswith("on")], case
        assert "&lt;img" in html, case
        _never_green_unless_ok(out[case]["model"])
    term = out["terminal"]["html"]
    assert 'data-live-stack-firewalled="true"' in term and "data-live-stack-card" not in term and "<img" not in term


# ------------------------------------------------------------------ 5. Playwright desktop + mobile, owner and viewer
VIEWPORTS = (("desktop_1440", {"width": 1440, "height": 900}), ("mobile_390", {"width": 390, "height": 844}),
             ("mobile_360", {"width": 360, "height": 800}))


def _api_static() -> dict[str, Any]:
    return {
        "/api/overview": {"ok": True, "health": {"bad": []}, "loops": [], "flags": [], "notices": [], "intel_summary": _intel_summary()},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
                         "readiness": {"items": []}, "allocation": {}},
        "/api/kill_status": _kill_status(pending=1),
        "/api/strategies": {"stacks": []},
        "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
        "/api/mainnet/liquidity": {},
        "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "open": [], "closed": []},
        "/api/runners": {"runners": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
    }


class _FakeApp:
    """The PC's routes for one Playwright pass: static files, fixed JSON, and per-route (code, body) for /api/live/*."""

    def __init__(self, role: str, live: dict[str, tuple[int, Any]]) -> None:
        index_tpl = (V2 / "index.html").read_text(encoding="utf-8")
        self.index = index_tpl.replace("{{TOKEN}}", "w61-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", role).replace("{{WHO}}", role)
        self.api = _api_static()
        self.live = live
        self.requested: list[str] = []
        self.posts: list[str] = []
        app = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                app.posts.append(urlparse(self.path).path)
                self._send(403, b'{"error":"no"}', "application/json")

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path in ("/", "/v2", "/v2/"):
                    return self._send(200, app.index.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/stream":
                    return self._send(200, b": ok\n\n", "text/event-stream")
                if path.startswith("/api/"):
                    app.requested.append(path)
                    code, body = app.live.get(path, (200, app.api.get(path, {})))
                    return self._send(code, json.dumps(body).encode("utf-8"), "application/json; charset=utf-8")
                for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                    if path.startswith(prefix):
                        asset = (base / path[len(prefix):]).resolve()
                        if asset.is_file() and str(asset).startswith(str(base.resolve())):
                            ctype = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
                            if asset.suffix == ".js":
                                ctype = "text/javascript; charset=utf-8"
                            return self._send(200, asset.read_bytes(), ctype)
                self.send_response(204)
                self.end_headers()

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


CSP_RECORDER = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"


def _layout_checks(page: Any, label: str, vp: dict[str, int]) -> None:
    widths = page.evaluate("() => Array.from(document.querySelectorAll('[data-live-stack-card]')).map((e) => e.getBoundingClientRect().width)")
    assert widths and max(widths) <= vp["width"], f"{label} card wider than viewport: {widths}"
    dims = page.evaluate("() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })")
    assert dims["d"] <= dims["w"] and dims["b"] <= dims["w"], f"{label} overflow: {dims}"
    assert page.evaluate("() => window.__csp") == [], f"{label} CSP violations"


def _owner_pass(pw: Any, live: dict[str, tuple[int, Any]], *, abort: tuple[str, ...] = (), expect: dict[str, str]) -> list[str]:
    app = _FakeApp("owner", live)
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in VIEWPORTS:
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    ctx.add_init_script(CSP_RECORDER)
                    page = ctx.new_page()
                    for path in abort:
                        page.route(f"**{path}", lambda route: route.abort())
                    errors: list[str] = []
                    allowed = ("/api/live/carry_runner", *abort) if live.get("/api/live/carry_runner", (200,))[0] != 200 else abort

                    def _console(m: Any, errors: list[str] = errors, allowed: tuple[str, ...] = allowed) -> None:
                        if m.type != "error":
                            return
                        url = (m.location or {}).get("url", "")
                        # The browser itself logs a failed resource load; only the reads this pass fails on purpose may do so.
                        if m.text.startswith("Failed to load resource") and allowed and any(a in url for a in allowed):
                            return
                        errors.append(f"console: {m.text} @ {url}")

                    page.on("console", _console)
                    page.on("pageerror", lambda e, errors=errors: errors.append(f"pageerror: {e}"))
                    page.goto(f"{app.url}/#/treasury/golive", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-live-stack="1"][data-live-stack-kill="ok"]', state="visible", timeout=15000)
                    page.wait_for_function("() => !document.querySelector('[data-live-stack-feed=\"READING\"]')", timeout=15000)
                    panel = page.locator('[data-live-stack="1"]')
                    assert panel.locator("[data-live-stack-card]").count() == 7
                    for cid, feed in expect.items():
                        card = panel.locator(f'[data-live-stack-card="{cid}"]')
                        assert card.get_attribute("data-live-stack-feed") == feed, (label, cid, card.get_attribute("data-live-stack-feed"))
                        if feed != "OK":
                            assert card.get_attribute("data-live-stack-tone") != "ok", (label, cid)
                    assert "MAINNET DISARMED" in panel.inner_text().upper()
                    assert panel.get_attribute("data-live-stack-viewer") == "false"
                    # Read-only: the panel holds no buttons or form controls.
                    assert panel.locator("button, input, select, form, [data-act]").count() == 0
                    _layout_checks(page, label, vp)
                    assert errors == [], f"{label} errors: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        app.close()
    assert app.posts == []
    return app.requested


def test_playwright_golive_live_stack_owner_desktop_and_mobile_zero_overflow():
    pw = pytest.importorskip("playwright.sync_api")
    ok, unk = _ok_payloads(), _unknown_payloads()
    # Pass 1: every feed answers (a mix of OK and UNKNOWN): strictly zero console errors.
    live = {ENDPOINTS[k]: (200, ok[k] if k in ("mt5_bridge", "relay_fanout", "rust_kernels") else unk[k]) for k in CARD_IDS}
    requested = _owner_pass(pw, live, expect={"mt5_bridge": "OK", "relay_fanout": "OK", "rust_kernels": "OK", "stage5_7": "UNKNOWN",
                                              "fleet_reconcile": "UNKNOWN", "ws_health": "UNKNOWN", "carry_fade": "UNKNOWN"})
    assert "/api/kill_status" in requested and set(ENDPOINTS.values()) <= set(requested)
    assert not [x for x in requested if x.startswith("/api/live/") and x not in ENDPOINTS.values()]
    # Pass 2: a 403 and a network failure: NO FEED cards, never green; only those two reads may log a failed load.
    live2 = dict(live)
    live2["/api/live/carry_runner"] = (403, {"error": "HTTP 403"})
    requested2 = _owner_pass(pw, live2, abort=("/api/live/kernels",),
                             expect={"carry_fade": "ERROR", "rust_kernels": "ERROR", "mt5_bridge": "OK"})
    assert "/api/live/carry_runner" in requested2


def test_playwright_viewer_live_stack_desktop_and_mobile_zero_overflow():
    pw = pytest.importorskip("playwright.sync_api")
    ok = _ok_payloads()
    viewer_payloads = {k: _viewer(v) for k, v in ok.items()}
    app = _FakeApp("viewer", {ENDPOINTS[k]: (200, viewer_payloads[k]) for k in CARD_IDS})
    sources = _base(live_feeds=_feeds(viewer_payloads))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in VIEWPORTS:
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    ctx.add_init_script(CSP_RECORDER)
                    page = ctx.new_page()
                    errors: list[str] = []
                    page.on("console", lambda m, errors=errors: errors.append(f"console: {m.text}") if m.type == "error" else None)
                    page.on("pageerror", lambda e, errors=errors: errors.append(f"pageerror: {e}"))
                    # Go live is owner-only: a view-only link is sent home and never reads a /api/live/* feed.
                    page.goto(f"{app.url}/#/treasury/golive", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_function("() => location.hash !== '#/treasury/golive' && !!window.ApexWarRoom", timeout=15000)
                    page.wait_for_timeout(600)
                    assert page.locator('[data-live-stack="1"]').count() == 0
                    # The panel itself, rendered from viewer payloads with the page's own CSS, in the page's main column.
                    res = page.evaluate("""(src) => {
                        const host = document.createElement('div');
                        host.id = 'w61-viewer-host';
                        host.innerHTML = window.ApexWarRoom.renderLiveStackStatus(src, { viewer: true });
                        const main = document.querySelector('#view');
                        main.insertBefore(host, main.firstChild);
                        const panel = host.querySelector('[data-live-stack="1"]');
                        const cards = Array.from(panel.querySelectorAll('[data-live-stack-card]'));
                        return { cards: cards.length, live: cards.filter((c) => c.dataset.liveStackFeed === 'OK').length,
                                 owner: panel.querySelectorAll('[data-live-stack-owner]').length, viewer: panel.dataset.liveStackViewer,
                                 controls: panel.querySelectorAll('button, input, select, form, [data-act]').length,
                                 widths: cards.map((c) => c.getBoundingClientRect().width),
                                 w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth };
                    }""", sources)
                    assert res["cards"] == 7 and res["live"] == 7 and res["owner"] == 0 and res["viewer"] == "true" and res["controls"] == 0, res
                    assert max(res["widths"]) <= vp["width"] and res["d"] <= res["w"] and res["b"] <= res["w"], f"{label} overflow: {res}"
                    assert page.evaluate("() => window.__csp") == [], f"{label} CSP violations"
                    assert errors == [], f"{label} errors: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        app.close()
    assert app.posts == [] and not [x for x in app.requested if x.startswith("/api/live/")], app.requested
