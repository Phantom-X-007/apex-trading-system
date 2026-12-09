"""Wave 62 A17 (Pure Lane A, v26.10.1 / apex-shell-v26-10-1): Risk > Liquidation and rate desks, a read-only panel group over the five #543 feeds.

GET /api/desk/{o4_alert, o2_liq_map_engine, o1_liquidation_shadow, o3_oracle_lag, r1_rate_map} answer the #530 envelope (status
OK/UNKNOWN, reason, age_s, stale_after_s, source; owner_detail dropped for viewers). desk_feeds_viz.js draws one card per desk (O4, O2,
O1, O3, R1, plus R2 from the r1 answer's own block). Verified offline:
  1. Lockstep, `node --check`, CSP 'self' invariants, read-only (no fetch/POST in the renderer), asset registration, audit 7/7, Lane A.
  2. Node VM, per panel: OK, UNKNOWN (reason + age, never green, no figures), 403, network error, viewer payload (no owner_detail,
     and owner_detail ignored on a viewer link even if present), a stale OK in the browser, a failed re-read after an OK, wrong feed.
  3. Strict escaping of every dynamic string and the APEX TERMINAL firewall.
  4. Headless Chromium for owner and viewer at 1440 / 390 / 360 behind CSP 'self' with fake endpoints: 0px overflow, zero
     console / page / CSP errors, the viewer asks for nothing the owner does not.
"""
from __future__ import annotations

import copy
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
DESK_JS = V2 / "desk_feeds_viz.js"
APP_JS = V2 / "app.js"
APP_CSS = V2 / "app.css"
INDEX = V2 / "index.html"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "object-src 'none'; form-action 'self'"
)
FEEDS = ["o4_alert", "o2_liq_map_engine", "o1_liquidation_shadow", "o3_oracle_lag", "r1_rate_map"]
ROUTES = [f"/api/desk/{k}" for k in FEEDS]
CARD_OF = {"o4_alert": "o4", "o2_liq_map_engine": "o2", "o1_liquidation_shadow": "o1", "o3_oracle_lag": "o3", "r1_rate_map": "r1"}
NOW_MS = 1_796_000_000_000
XSS = '<img src=x onerror="alert(1)">'


# ------------------------------------------------------------------ fixtures: the #543 payload shapes
def _env(feed: str, status: str = "OK", reason: str = "OK", age: float | None = 5.0, stale: float = 900.0, source: str = "x.json", **kw: Any) -> dict:
    return {"schema": "apex.live.status_feed.v1", "feed": feed, "status": status, "reason": reason, "as_of_utc": "2026-12-04T09:00:00Z",
            "age_s": age, "stale_after_s": stale, "source": source, **kw}


def _r2_block(status: str = "OK") -> dict:
    b = {"source": "r2_paper_book.json", "status": status, "reason": "OK" if status == "OK" else "MISSING", "age_s": 60.0 if status == "OK" else None,
         "stale_after_s": 10800.0, "registration_status": "PENDING_NOT_IN_HL_EDGE", "verdict": "UNREGISTERED_NO_VERDICT",
         "verdict_note": "no verdict until the R2 trial is registered in docs/HL_EDGE.md; figures are paper telemetry"}
    if status == "OK":
        b.update({"snapshots": 42, "first_as_of_utc": "2026-12-01T00:00:00Z", "last_as_of_utc": "2026-12-04T08:00:00Z",
                  "variants": ["base", "tight"], "dropped_records": {"stale": 2}})
    return b


def ok_payloads() -> dict[str, dict]:
    o4_common = {"armed": None, "mode": "SHADOW", "blocks": "OPENING_ORDERS_ONLY_REDUCTIONS_NEVER_BLOCKED",
                 "shadow": {"status": "OK", "reason": "OK", "age_s": 4.0},
                 "live": {"status": "UNKNOWN", "reason": "GATE_PATH_ENV_NOT_SET_IN_APP", "age_s": None},
                 "last_poll": {"status": "OK", "at_utc": "2026-12-04T09:00:00Z", "errors": 0}}
    return {
        "o4_alert": _env("o4_alert", age=4.0, stale=30.0, source="o4_manipulation_alert.json", **o4_common,
                         vetoed_tokens=["PEPE", "WIF"], veto_reasons={"PEPE": ["OI_SPIKE", "BOOK_THIN"], "WIF": ["WASH_PATTERN"]},
                         watch=["BONK"], input_age_s=4.0, evaluated_at_utc="2026-12-04T09:00:00Z",
                         owner_detail={"env": {"arm_env_present": False, "gate_path_env_present": False, "env_scope": "this app process only"},
                                       "coins": {"PEPE": {"veto": True, "watched": False, "metrics": {}}}, "config": {},
                                       "last_poll_errors": [{"source": "hl_info", "code": "TIMEOUT"}], "last_poll_action": {}}),
        "o2_liq_map_engine": _env("o2_liq_map_engine", stale=10800.0, source="o2_liq_map_engine.json", snapshot="2026-12-04T08",
                                  snapshot_at_utc="2026-12-04T08:00:00Z", status_counts={"OK": 2, "NO_MARKET_CONTEXT": 1}, non_flat_coins=["ETH"],
                                  coins={"BTC": {"status": "OK", "magnet_action": "FLAT", "ride_chain_action": "FLAT", "o4_self_defence_veto": False,
                                                 "dense_long_count": 2, "dense_short_count": 1,
                                                 "nearest_dense_long": {"side": "long", "distance_pct": "1.85"}, "nearest_dense_short": None},
                                         "ETH": {"status": "OK", "magnet_action": "FRONT_RUN_LONG", "ride_chain_action": "FLAT", "o4_self_defence_veto": True,
                                                 "dense_long_count": 1, "dense_short_count": 3,
                                                 "nearest_dense_long": {"side": "long", "distance_pct": "0.92"},
                                                 "nearest_dense_short": {"side": "short", "distance_pct": "2.4"}},
                                         "SOL": {"status": "NO_MARKET_CONTEXT:depth"}},
                                  owner_detail={"coins": {"ETH": {"nearest_dense_long": {"side": "long", "distance_pct": "0.92", "total_notional_usd": "4100000.5"}}}}),
        "o1_liquidation_shadow": _env("o1_liquidation_shadow", stale=1800.0, source="o1_liquidation_shadow_daily.json",
                                      generated_at_utc="2026-12-04T09:00:00Z", events_logged=31, tampered_rows_ignored=0,
                                      days=[{"utc_day": "2026-12-04", "events": 5, "won_events": 2, "verdicts": {"WON": 2, "LOST_LATENCY": 3},
                                             "latency": {"head_lag_ms": "MEASURED", "submit_ms": "ASSUMED"}},
                                            {"utc_day": "2026-12-03", "events": 9, "won_events": 4, "verdicts": {"WON": 4, "LOST_LATENCY": 5},
                                             "latency": {"head_lag_ms": "MIXED"}}],
                                      week={"days": ["2026-12-04", "2026-12-03"], "week_complete": False, "events": 14, "won_events": 6},
                                      latency_labels={"head_lag_ms": "MEASURED", "submit_ms": "ASSUMED", "detect_ms": "MIXED"},
                                      owner_detail={"days": {"2026-12-04": {"gross_bonus_usd": "12.5", "net_bonus_usd": "7.25", "won_net_bonus_usd": "7.25"}},
                                                    "week_won_net_bonus_usd": "19.75"}),
        "o3_oracle_lag": _env("o3_oracle_lag", stale=900.0, source="o3_oracle_lag.json", poll_status="OK", recorded_at_utc="2026-12-04T09:00:00Z",
                              last_poll={"status": "OK", "at_utc": "2026-12-04T09:00:00Z", "errors": 0},
                              feeds=[{"feed_key": "chainlink:ETH/USD:arbitrum", "feed_kind": "chainlink", "asset": "ETH", "chain": "arbitrum", "consumers": ["aave"]}],
                              per_feed={"chainlink:ETH/USD:arbitrum": {"rows": 120, "lag_clock": "CHAIN_BLOCK_TS", "cross_clock": "CEX_EXCHANGE_TS",
                                                                      "lag_ms_p50": 820, "lag_ms_p90": 2100, "lag_ms_p99": 5400, "lag_ms_max": 9000,
                                                                      "cex_venues": ["binance"]}},
                              history={"rows_read": 130, "rows_verified": 130, "rows_failed_verification": 0, "observations_scored": 120,
                                       "observations_rejected": 10, "actionable_observations": 3, "fillable_actionable_observations": 1},
                              latest_poll={"total_observations": 6, "actionable_count": 1, "data_verdict": "COLLECTING"}, errors=0,
                              owner_detail={"latest_poll": {}, "errors": [{"source": "rpc", "code": "RATE_LIMIT"}]}),
        "r1_rate_map": _env("r1_rate_map", stale=10800.0, source="usd_rate_map.json", as_of_utc="2026-12-04T08:00:00Z",
                            counts={"valid_rate_count": 18, "valid_box_count": 2, "rejected_count": 1},
                            cheapest_borrow={"venue": "aave", "instrument": "USDC", "tenor_label": "floating", "category": "defi_borrow", "effective_borrow_apr_pct": "4.1"},
                            highest_carry_or_lend={"venue": "hl", "instrument": "BTC-PERP", "tenor_label": "1h", "category": "funding", "effective_lend_carry_apr_pct": "11.2"},
                            headline_net_spread_pct="7.1", quotes_by_venue={"aave": 4, "hl": 10, "okx": 4}, okx_funding_quotes=4, r2=_r2_block("OK"),
                            owner_detail={"borrow_ladder": [{"venue": "aave", "instrument": "USDC", "tenor_label": "floating", "category": "defi_borrow",
                                                             "effective_borrow_apr_pct": "4.1", "cost_drag_apr_pct": "0.1", "available_liquidity_usd": "9000000", "is_offshore": False}],
                                          "lend_carry_ladder": [], "stress_gate": {"passed": True}, "rejected_codes": {"STALE": 1},
                                          "r2": {"variants": {"base": {"total_pnl_usd": "12.40"}, "tight": {"total_pnl_usd": "-3.10"}}}}),
    }


def viewer_payloads() -> dict[str, dict]:
    out = copy.deepcopy(ok_payloads())
    for v in out.values():
        v.pop("owner_detail", None)
    return out


def unknown_payloads() -> dict[str, dict]:
    """What each reader answers for a stale or missing source: no figure a panel would draw green."""
    o4 = _env("o4_alert", status="UNKNOWN", reason="STALE", age=95.0, stale=30.0, source="gate path (APEX_MANIPULATION_ALERT_PATH)",
              armed=None, mode=None, blocks="OPENING_ORDERS_ONLY_REDUCTIONS_NEVER_BLOCKED",
              shadow={"status": "OK", "reason": "OK", "age_s": 3.0}, live={"status": "UNKNOWN", "reason": "STALE", "age_s": 95.0}, last_poll=None,
              owner_detail={"env": {"arm_env_present": True, "gate_path_env_present": True, "env_scope": "this app process only"}})
    return {
        "o4_alert": o4,
        "o2_liq_map_engine": _env("o2_liq_map_engine", status="UNKNOWN", reason="MISSING", age=None, stale=10800.0, source="o2_liq_map_engine.json"),
        "o1_liquidation_shadow": _env("o1_liquidation_shadow", status="UNKNOWN", reason="SEAL_SEAL_MISMATCH", age=40.0, stale=1800.0),
        "o3_oracle_lag": _env("o3_oracle_lag", status="UNKNOWN", reason="STALE", age=4000.0, stale=900.0,
                              last_poll={"status": "NO_VALID_OBSERVATION", "at_utc": "2026-12-04T09:00:00Z", "errors": 2}),
        "r1_rate_map": _env("r1_rate_map", status="UNKNOWN", reason="FUTURE_TIMESTAMP", age=-600.0, stale=10800.0, r2=_r2_block("UNKNOWN"),
                            owner_detail={"r2": {}}),
    }


def _sources(payloads: dict[str, dict], at: int = NOW_MS) -> dict[str, dict]:
    return {k: {"body": v, "at": at} for k, v in payloads.items()}


# ------------------------------------------------------------------ Node VM harness
NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
const sandbox = { console };
sandbox.window = sandbox; sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), sandbox, { filename: "desk_feeds_viz.js" });
const X = sandbox.ApexDeskFeeds;
const out = {};
for (const [k, v] of Object.entries(data.cases || {})) {
  const m = X.normalizeDeskFeeds(v.sources, v.opts || {});
  out[k] = { html: X.renderDesksPanel(v.sources, v.opts || {}),
             states: Object.fromEntries(m.cards.map((c) => [c.id, { state: c.fs.state, label: c.fs.label, tone: c.fs.tone, reason: c.fs.reason }])),
             tally: m.tally, viewer: m.viewer };
}
process.stdout.write(JSON.stringify(out));
"""


def _run(cases: dict[str, Any]) -> dict[str, Any]:
    res = subprocess.run([NODE, "-e", NODE_HARNESS, str(DESK_JS)], input=json.dumps({"cases": cases}),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"Node VM failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout)


def _card(html: str, cid: str) -> str:
    m = re.search(r'<article class="dsk-card[^"]*" data-desk-card="' + cid + r'".*?</article>', html, re.S)
    assert m, cid
    return m.group(0)


def _opts(viewer: bool = False) -> dict:
    return {"viewer": viewer, "now": NOW_MS + 1000, "edition": "prime"}


# ------------------------------------------------------------------ 1. Lockstep, syntax, CSP, read-only, registration, audit, lane
def test_wave62_lockstep_syntax_csp_registration_audit_and_lane_a():
    assert V.VERSION == "26.10.1" and V.SHELL == "apex-shell-v26-10-1"
    sw = SW_JS.read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw
    assert NODE is not None, "Node.js is required for JS syntax verification"
    for js in (SW_JS, DESK_JS, APP_JS):
        r = subprocess.run([NODE, "--check", str(js)], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"node --check failed on {js.name}: {r.stderr}"
    desk = DESK_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in desk and b"\r" not in DESK_JS.read_bytes()
    for txt in (desk, APP_CSS.read_text(encoding="utf-8")):
        assert "http://" not in txt.lower() and "https://" not in txt.lower()
        assert "eval(" not in txt and "new Function" not in txt
        assert not re.search(r"\bon[a-z]+\s*=", txt, re.IGNORECASE)
    # The renderer is pure: no network, no storage, no controls.
    for bad in ("fetch(", "XMLHttpRequest", "post(", "localStorage", "sessionStorage", "/api/control", "<button", "<input", "<form", "<select", "data-act"):
        assert bad not in desk, bad
    app = APP_JS.read_text(encoding="utf-8")
    assert '["warroom", "War room"], ["desks", "Liquidation and rate desks"]' in app
    assert '.concat(rt && rt.tab === "desks" ? deskFeedNeeds() : [])' in app and 'if (rt && rt.tab === "desks") return exp + desksHtml();' in app
    assert 'function deskFeedNeeds() { return wireEdition() === WIRE_TERMINAL ? [] : DESK_FEED_PATHS.map((p) => [p]); }' in app
    assert re.search(r'const DESK_FEED_PATHS = \[(.*?)\];', app).group(1) == ", ".join(f'"{r}"' for r in ROUTES)
    assert 'mnemonic: "LIQDESKS"' in app and 'go: "#/risk/desks"' in app
    block = app[app.index("function desksHtml()"):app.index("function goliveHtml()")]
    assert "post(" not in block and "fetch(" not in block and "owner_detail" not in block
    # Fresh-only feeds are never kept on this device, so a stale OK is never shown from storage.
    rx = re.compile(re.search(r"const NEVER_KEPT = (/.+?/);", app).group(1)[1:-1].replace("\\/", "/"))
    assert all(rx.match(r) for r in ROUTES) and not rx.match("/api/desk") and not rx.match("/api/desk?x=1")
    # The new script is served, precached and treated as the app's own code.
    assert '<script src="/v2/desk_feeds_viz.js"></script>' in INDEX.read_text(encoding="utf-8")
    assert '"/v2/desk_feeds_viz.js"' in re.search(r"const V2_PRECACHE = \[(.*?)\];", sw, re.S).group(1)
    assert "|desk_feeds_viz)\\.(js|css)$/" in sw

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True and audit["critical_violations"] == [] and len(audit["checks"]) == 7, audit
    lg = LG.evaluate_paths(["apex/app/static/v2/desk_feeds_viz.js", "apex/app/static/v2/app.js", "apex/app/static/v2/app.css",
                            "apex/app/static/v2/index.html", "apex/app/static/sw.js", "apex/app/version.py",
                            "tests/test_wave62_desk_feeds_panel.py"])
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_A" and lg["lane_b_files"] == [], lg


# ------------------------------------------------------------------ 2. Node VM: per-panel states
@needs_node
def test_all_ok_owner_renders_every_card_green_with_owner_detail():
    out = _run({"ok": {"sources": _sources(ok_payloads()), "opts": _opts()}})["ok"]
    assert out["states"] == {c: {"state": "OK", "label": "OK", "tone": "ok", "reason": "OK"} for c in ("o4", "o2", "o1", "o3", "r1", "r2")}
    assert out["tally"]["OK"] == 6
    h = out["html"]
    assert h.count('data-desk-card="') == 6 and h.count('data-desk-state="OK"') == 6
    assert 'data-desk-viewer="false"' in h and "data-desk-o4-banner" not in h and 'data-desk-o4="OK"' in h
    o4 = _card(h, "o4")
    assert 'data-desk-o4-mode="SHADOW"' in o4 and 'data-desk-o4-armed="unknown"' in o4 and "ARMED NOT OBSERVED" in o4
    assert "PEPE" in o4 and "OI_SPIKE, BOOK_THIN" in o4 and "WASH_PATTERN" in o4 and "WATCH BONK" in o4
    assert "Opening orders only; reductions are never blocked" in o4 and "GATE_PATH_ENV_NOT_SET_IN_APP" in o4
    assert 'data-desk-owner-detail="1"' in o4 and "TIMEOUT@hl_info" in o4 and "Gate path env (this app)" in o4
    o2 = _card(h, "o2")
    assert "FRONT_RUN_LONG" in o2 and "VETO" in o2 and "NO_MARKET_CONTEXT:depth" in o2 and "0.92% · $4,100,000.5" in o2 and "1.85%" in o2
    assert o2.index("ETH") < o2.index("BTC") < o2.index("SOL"), "non-flat coins first, failed coins last"
    o1 = _card(h, "o1")
    assert "head_lag_ms MEASURED" in o1 and "submit_ms ASSUMED" in o1 and "detect_ms MIXED" in o1
    assert "14 events · 6 won · incomplete (2 d)" in o1 and ">3<" in o1 and "$7.25" in o1 and "$19.75" in o1
    o3 = _card(h, "o3")
    assert "chainlink:ETH/USD:arbitrum" in o3 and ">820<" in o3 and ">2100<" in o3 and ">5400<" in o3
    assert "lag CHAIN_BLOCK_TS · cross CEX_EXCHANGE_TS" in o3 and "RATE_LIMIT@rpc" in o3 and "COLLECTING" in o3
    r1 = _card(h, "r1")
    assert "aave USDC floating · 4.1%" in r1 and "hl BTC-PERP 1h · 11.2%" in r1 and "okx ×4" in r1 and "Borrow ladder" in r1 and "$9,000,000" in r1
    r2 = _card(h, "r2")
    assert 'data-desk-r2-verdict="none"' in r2 and "NO VERDICT" in r2 and "No verdict until the R2 trial is registered" in r2
    assert "PENDING_NOT_IN_HL_EDGE" in r2 and "DROPPED stale ×2" in r2 and "$12.4" in r2 and "−$3.1" in r2


@needs_node
def test_unknown_reads_unknown_with_reason_and_age_never_green_and_never_draws_figures():
    out = _run({"unk": {"sources": _sources(unknown_payloads()), "opts": _opts()}})["unk"]
    st = out["states"]
    assert all(v["state"] == "UNKNOWN" and v["label"] == "UNKNOWN" and v["tone"] == "bad" for v in st.values()), st
    assert st["o4"]["reason"] == "STALE" and st["o2"]["reason"] == "MISSING" and st["o1"]["reason"] == "SEAL_SEAL_MISMATCH"
    assert st["r1"]["reason"] == "FUTURE_TIMESTAMP" and st["r2"]["reason"] == "MISSING"
    h = out["html"]
    assert 'data-desk-state="OK"' not in h and 'class="pill ok"' not in h, "nothing UNKNOWN may draw green"
    # O4: a prominent alert, at the top and in the card, saying a stale gate blocks openings.
    assert h.count('role="alert"') == 1 and 'data-desk-o4-banner="1"' in h and h.count('data-desk-o4-alert="1"') == 2
    o4 = _card(h, "o4")
    assert "O4 manipulation alert UNKNOWN" in o4 and "STALE — the newest file is older than its stale limit" in o4 and "1.6 min old" in o4
    assert "blocks every opening order" in o4 and "MODE UNKNOWN" in o4 and "PEPE" not in o4 and "No coin is vetoed" not in o4
    assert "Gate path env (this app)" in o4 and "present" in o4      # owner sees env presence on UNKNOWN too
    o2 = _card(h, "o2")
    assert "MISSING — the writer has not produced this file yet" in o2 and "age unknown" in o2 and "<table" not in o2
    assert "the file&#39;s seal or schema did not verify" in _card(h, "o1")
    o3 = _card(h, "o3")
    assert "STALE" in o3 and "66.7 min old" in o3 and "NO_VALID_OBSERVATION" in o3 and "p50" not in o3
    r1 = _card(h, "r1")
    assert "FUTURE_TIMESTAMP" in r1 and "in 10.0 min" in r1 and "Cheapest borrow" not in r1
    r2 = _card(h, "r2")
    assert "NO VERDICT" in r2 and "MISSING" in r2 and "Snapshots" not in r2


@needs_node
def test_403_network_error_reading_and_failed_reread_read_no_feed_never_green():
    ok = ok_payloads()
    cases = {
        "forbidden": {"sources": {k: {"err": "HTTP 403", "errAt": NOW_MS} for k in FEEDS}, "opts": _opts()},
        "licence": {"sources": {k: {"err": "not part of the APEX TERMINAL licence", "errAt": NOW_MS} for k in FEEDS}, "opts": _opts()},
        "network": {"sources": {k: {"err": "Failed to fetch", "errAt": NOW_MS} for k in FEEDS}, "opts": _opts()},
        "reading": {"sources": {}, "opts": _opts()},
        # an OK read followed by a failed re-read: the old OK must not stay green
        "reread": {"sources": {k: {"body": ok[k], "at": NOW_MS - 5000, "err": "HTTP 502", "errAt": NOW_MS} for k in FEEDS}, "opts": _opts()},
    }
    out = _run(cases)
    for name in ("forbidden", "licence"):
        st = out[name]["states"]
        assert all(v["state"] == "FORBIDDEN" and v["label"] == "NOT PERMITTED" and v["tone"] == "bad" for v in st.values()), (name, st)
        assert 'data-desk-tally="nofeed">6 NO FEED' in out[name]["html"]
    for name in ("network", "reread"):
        st = out[name]["states"]
        assert all(v["state"] == "NO_FEED" and v["label"] == "NO FEED" and v["tone"] == "bad" for v in st.values()), (name, st)
        h = out[name]["html"]
        assert 'class="pill ok"' not in h and "PEPE" not in h and "FRONT_RUN_LONG" not in h and "4.1%" not in h
        assert 'data-desk-o4-banner="1"' in h and "O4 manipulation alert NO FEED" in h
    assert "Failed to fetch" in out["network"]["html"] and "HTTP 502" in out["reread"]["html"]
    rd = out["reading"]
    assert all(v["state"] == "READING" and v["tone"] == "warn" for v in rd["states"].values())
    assert 'class="pill ok"' not in rd["html"] and 'data-desk-tally="reading">6 READING' in rd["html"]


@needs_node
def test_viewer_payload_renders_without_owner_detail_and_ignores_it_if_present():
    out = _run({
        "viewer": {"sources": _sources(viewer_payloads()), "opts": _opts(viewer=True)},
        # defence in depth: even if an answer carried owner_detail, a viewer link never draws it
        "leak": {"sources": _sources(ok_payloads()), "opts": _opts(viewer=True)},
        "leak_unknown": {"sources": _sources(unknown_payloads()), "opts": _opts(viewer=True)},
    })
    for name, case in out.items():
        h = case["html"]
        assert case["viewer"] is True and 'data-desk-viewer="true"' in h and 'data-desk-viewer-note="1"' in h
        assert "data-desk-owner-detail" not in h, name
        for owner_only in ("$7.25", "$19.75", "$4,100,000.5", "TIMEOUT@hl_info", "RATE_LIMIT@rpc", "Borrow ladder", "$12.4", "Gate path env", "$9,000,000"):
            assert owner_only not in h, (name, owner_only)
    v = out["viewer"]
    assert all(s["state"] == "OK" for s in v["states"].values())
    h = v["html"]
    assert "PEPE" in h and "FRONT_RUN_LONG" in h and "0.92%" in h and "head_lag_ms MEASURED" in h and ">820<" in h and "aave USDC floating · 4.1%" in h
    assert "NO VERDICT" in h and "Net bonus (paper)" not in h


@needs_node
def test_stale_in_browser_wrong_feed_malformed_and_verdict_claim_fail_closed():
    ok = ok_payloads()
    stale_src = _sources(ok, at=NOW_MS - 60_000)            # O4 says 4 s old with a 30 s limit, but the browser read it 60 s ago
    wrong = copy.deepcopy(ok)
    wrong["o2_liq_map_engine"]["feed"] = "o4_alert"
    wrong["o1_liquidation_shadow"] = {"status": "GREEN", "days": []}
    wrong["o3_oracle_lag"]["reason"] = "STALE"                 # status OK with a non-OK reason is not OK
    wrong["r1_rate_map"]["r2"]["verdict"] = "PASSED"
    out = _run({"stale": {"sources": stale_src, "opts": _opts()}, "wrong": {"sources": _sources(wrong), "opts": _opts()}})
    s = out["stale"]["states"]
    assert s["o4"]["state"] == "UNKNOWN" and s["o4"]["reason"] == "STALE_IN_BROWSER" and s["o2"]["state"] == "OK"
    assert 'data-desk-o4-banner="1"' in out["stale"]["html"] and "PEPE" not in _card(out["stale"]["html"], "o4")
    w = out["wrong"]["states"]
    assert w["o2"] == {"state": "NO_FEED", "label": "NO FEED", "tone": "bad", "reason": "WRONG_FEED"}
    assert w["o1"]["state"] == "NO_FEED" and w["o1"]["reason"] == "MALFORMED_ANSWER"
    assert w["o3"]["state"] == "UNKNOWN" and w["r1"]["state"] == "OK"
    assert w["r2"]["state"] == "UNKNOWN" and w["r2"]["reason"] == "VERDICT_CLAIM_REFUSED"
    r2 = _card(out["wrong"]["html"], "r2")
    assert "PASSED" not in r2 and "NO VERDICT" in r2


@needs_node
def test_desk_feeds_back_off_after_failures_with_the_existing_err_cooldown():
    """A failed /api/desk/* read waits 15 s, then 30, 60, 120 s (A14's errCooldown, widened to the desk feeds); others stay at 15 s."""
    app = APP_JS.read_text(encoding="utf-8")
    fn = re.search(r"function errCooldown\(path, d\) \{[\s\S]*?\n\}", app).group(0)
    assert "if (d && d.errAt && Date.now() - d.errAt < errCooldown(path, d)) return;" in app
    js = (fn + "\nconst o = {}; for (const n of [1, 2, 3, 4, 5, 9]) o[n] = errCooldown('/api/desk/o4_alert', { errN: n });"
          "\no.live = errCooldown('/api/live/kernels', { errN: 3 }); o.other = errCooldown('/api/desk', { errN: 6 });"
          "\nprocess.stdout.write(JSON.stringify(o));")
    res = subprocess.run([NODE, "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert [out[k] for k in ("1", "2", "3", "4", "5", "9")] == [15000, 30000, 60000, 120000, 120000, 120000]
    assert out["live"] == 60000 and out["other"] == 15000


# ------------------------------------------------------------------ 3. Escaping and the TERMINAL firewall
class _Inspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((k.lower(), v or "") for k, v in attrs)


def _poison(v: Any, keep: tuple = ("status", "reason", "feed", "age_s", "stale_after_s", "verdict")) -> Any:
    """Every string (and every list) carries a script tag, except the envelope fields that decide the state."""
    if isinstance(v, dict):
        return {k: (x if k in keep else _poison(x, keep)) for k, x in v.items()}
    if isinstance(v, list):
        return [_poison(x, keep) for x in v] + [XSS]
    if isinstance(v, str):
        return XSS + v
    return v


@needs_node
def test_every_dynamic_string_is_escaped_and_terminal_is_firewalled():
    evil = {k: _poison(v) for k, v in ok_payloads().items()}
    evil["o2_liq_map_engine"]["coins"][XSS] = {"status": XSS}
    evil["o3_oracle_lag"]["per_feed"][XSS] = {"rows": XSS, "lag_clock": XSS, "lag_ms_p50": XSS}
    unk = {k: _poison(v, ("status", "feed", "age_s", "stale_after_s", "verdict")) for k, v in unknown_payloads().items()}
    out = _run({
        "evil": {"sources": _sources(evil), "opts": _opts()},
        "evil_unknown": {"sources": _sources(unk), "opts": _opts()},
        "evil_err": {"sources": {k: {"err": XSS, "errAt": NOW_MS} for k in FEEDS}, "opts": _opts()},
        "terminal": {"sources": _sources(evil), "opts": {"edition": "terminal"}},
    })
    for name in ("evil", "evil_unknown", "evil_err"):
        h = out[name]["html"]
        assert "<img" not in h and "<script" not in h.lower(), name
        p = _Inspector()
        p.feed(h)
        assert "img" not in p.tags and "script" not in p.tags, name
        assert not [k for k, _ in p.attrs if k.startswith("on")], name
        assert "&lt;img" in h, name
    term = out["terminal"]["html"]
    assert 'data-desk-feeds-firewalled="true"' in term and "data-desk-card" not in term and "<img" not in term


# ------------------------------------------------------------------ 4. Playwright: owner and viewer, desktop + mobile
def _serve(role: str, desk: dict[str, dict], requested: list[str]):
    index_tpl = INDEX.read_text(encoding="utf-8")
    api_static: dict[str, Any] = {
        "/api/overview": {"ok": True, "health": {"bad": []}, "loops": [], "flags": [], "notices": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
                         "readiness": {"items": []}, "allocation": {}},
        "/api/kill_status": {"mainnet": {"armed": False, "halt": {"active": False}, "flatten": {"active": False}}, "unified": {"overall_severity": "ok"}},
        "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
        "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "open": [], "closed": []},
        "/api/runners": {"runners": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
        **desk,
    }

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

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/v2", "/v2/"):
                html = index_tpl.replace("{{TOKEN}}", "w62-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", role).replace("{{WHO}}", role)
                return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/stream":
                return self._send(200, b": ok\n\n", "text/event-stream")
            if path.startswith("/api/"):
                requested.append(path)
                return self._send(200, json.dumps(api_static.get(path, {})).encode("utf-8"), "application/json; charset=utf-8")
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

    httpd = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _fresh(payloads: dict[str, dict]) -> dict[str, dict]:
    """The fake server answers at request time, so every OK answer is fresh (age_s small) whenever the page reads it."""
    return {f"/api/desk/{k}": v for k, v in payloads.items()}


def test_playwright_risk_desks_owner_and_viewer_desktop_and_mobile_zero_overflow():
    pw = pytest.importorskip("playwright.sync_api")
    viewer_desk = viewer_payloads()
    viewer_desk["o4_alert"] = {k: v for k, v in unknown_payloads()["o4_alert"].items() if k != "owner_detail"}
    runs = (("owner", _fresh(ok_payloads()), "OK"), ("viewer", _fresh(viewer_desk), "UNKNOWN"))
    viewports = (("desktop_1440", {"width": 1440, "height": 900}), ("mobile_390", {"width": 390, "height": 844}),
                 ("mobile_360", {"width": 360, "height": 800}))
    csp_recorder = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"
    asked: dict[str, set[str]] = {}
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for role, desk, o4_state in runs:
                requested: list[str] = []
                httpd, base_url = _serve(role, desk, requested)
                try:
                    for label, vp in viewports:
                        ctx = browser.new_context(viewport=vp, service_workers="block")
                        ctx.add_init_script(csp_recorder)
                        page = ctx.new_page()
                        errors: list[str] = []
                        page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
                        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                        page.goto(f"{base_url}/#/risk/desks", wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_selector(f'[data-desk-feeds="1"][data-desk-o4="{o4_state}"]', state="visible", timeout=15000)
                        page.wait_for_function("() => document.querySelectorAll('[data-desk-card][data-desk-state=\"READING\"]').length === 0", timeout=15000)
                        panel = page.locator('[data-desk-feeds="1"]')
                        assert panel.locator("[data-desk-card]").count() == 6
                        assert panel.get_attribute("data-desk-viewer") == ("true" if role == "viewer" else "false")
                        assert panel.locator("button, input, select, form, [data-act]").count() == 0, "read-only panel"
                        if role == "owner":
                            assert panel.locator('[data-desk-state="OK"]').count() == 6
                            assert panel.locator("[data-desk-owner-detail]").count() >= 4
                        else:
                            assert panel.locator('[data-desk-card="o4"][data-desk-state="UNKNOWN"]').count() == 1
                            assert panel.locator('[data-desk-o4-banner="1"]').is_visible()
                            assert panel.locator("[data-desk-owner-detail]").count() == 0
                            assert panel.locator('[data-desk-state="OK"]').count() == 5
                        assert "NO VERDICT" in panel.inner_text()
                        if label.startswith("mobile"):
                            widths = page.evaluate("() => Array.from(document.querySelectorAll('[data-desk-card]')).map((e) => e.getBoundingClientRect().right)")
                            assert widths and max(widths) <= vp["width"], f"{role} {label} card past the viewport: {widths}"
                        dims = page.evaluate("() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })")
                        assert dims["d"] <= dims["w"] and dims["b"] <= dims["w"], f"{role} {label} overflow: {dims}"
                        assert page.evaluate("() => window.__csp") == [], f"{role} {label} CSP violations"
                        assert errors == [], f"{role} {label} errors: {errors}"
                        ctx.close()
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                asked[role] = set(requested)
        finally:
            browser.close()
    for role in ("owner", "viewer"):
        assert set(ROUTES) <= asked[role], (role, asked[role])
    assert asked["viewer"] <= asked["owner"], f"the viewer asked for more than the owner: {asked['viewer'] - asked['owner']}"
