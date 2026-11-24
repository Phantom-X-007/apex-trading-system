"""Offline Python + Node VM + Headless Canvas verification suite for:
  1. ``apex/app/venue_connectivity.py`` (4-layer 11-venue connectivity diagnostics & overlay)
  2. ``apex/app/static/v2/venue_hub.js`` (Interactive Venue Hub + Compact Overview Grid)
  3. ``apex/app/static/v2/cockpit_viz.js`` (3-Tier Execution Topology Canvas Constellation)
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

from apex.app.cockpit_data import build_venue_constellation
from apex.app.venue_connectivity import (
    VALID_LAYER_STATES,
    VALID_STATUS_TONES,
    build_venue_connectivity_payload,
)

ROOT = Path(__file__).resolve().parents[1]
VC_PY = ROOT / "apex" / "app" / "venue_connectivity.py"
VH_JS = ROOT / "apex" / "app" / "static" / "v2" / "venue_hub.js"
VIZ_JS = ROOT / "apex" / "app" / "static" / "v2" / "cockpit_viz.js"

EXPECTED_VENUE_IDS = (
    "hyperliquid_testnet",
    "hyperliquid_mainnet",
    "intafaced",
    "binance",
    "bybit",
    "okx",
    "deribit",
    "hyperevm",
    "solana_jito",
    "icmarkets",
    "ccxt_cluster",
)

EXPECTED_CONSTELLATION_IDS = (
    "hyperliquid",
    "intafaced",
    "binance",
    "bybit",
    "okx",
    "deribit",
    "hyperevm",
    "solana_jito",
    "icmarkets",
    "ccxt_cluster",
)


class _HtmlAuditParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        for k, v in attrs:
            self.attrs.append((tag.lower(), k.lower(), v or ""))


# --------------------------------------------------------------------------- 1. AST stdlib purity
def test_venue_connectivity_uses_python_stdlib_only():
    tree = ast.parse(VC_PY.read_text(encoding="utf-8"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed, f"non-stdlib import in venue_connectivity.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0 and node.module is not None
            top = node.module.split(".")[0]
            assert top in allowed, f"non-stdlib from-import in venue_connectivity.py: {node.module}"


# --------------------------------------------------------------------------- 2. 11 venues, modules & JSON safety
def test_venue_connectivity_all_11_venues_verified_modules_and_rfc8259_json():
    payload = build_venue_connectivity_payload(root=ROOT)

    # Strict RFC-8259 JSON (no NaN / Inf)
    raw = json.dumps(payload, allow_nan=False)
    assert raw
    assert payload["read_only"] is True

    venues = payload["venues"]
    assert len(venues) == 11
    assert [v["id"] for v in venues] == list(EXPECTED_VENUE_IDS)

    by_id = {v["id"]: v for v in venues}

    required_keys = {
        "id",
        "constellation_id",
        "label",
        "short_label",
        "tier",
        "topology_side",
        "role",
        "asset_classes",
        "headline_status",
        "status_tone",
        "pipeline",
        "telemetry",
        "verified_modules",
        "verified_loc_total",
        "risk_guardrails",
        "next_promotion_step",
        "deep_link",
        "live_order_capable",
    }
    required_layers = ("data_feed", "adapter_engine", "auth_custody", "execution_path")
    required_telemetry = {
        "coins",
        "feed_fresh",
        "feed_age_s",
        "market_open",
        "market_session_note",
        "carry_clock",
        "taker_bp",
        "maker_bp",
        "fee_verified",
        "unverified_fields",
        "latency_ms",
        "latency_measured",
        "clock_skew_s",
        "resting_stops",
        "cap_usd",
    }

    for v in venues:
        assert required_keys <= set(v.keys()), f"missing keys on {v['id']}"
        assert v["topology_side"] in ("left", "right")
        assert v["status_tone"] in VALID_STATUS_TONES
        assert v["deep_link"].startswith("#/")
        assert isinstance(v["asset_classes"], list) and len(v["asset_classes"]) >= 1
        assert isinstance(v["risk_guardrails"], list) and len(v["risk_guardrails"]) >= 2
        assert isinstance(v["next_promotion_step"], str) and len(v["next_promotion_step"]) > 20

        # 4 explicit pipeline layers
        for lk in required_layers:
            layer = v["pipeline"][lk]
            assert layer["state"] in VALID_LAYER_STATES
            assert isinstance(layer["label"], str) and layer["label"]
            assert isinstance(layer["detail"], str) and layer["detail"]

        # Telemetry keys
        assert required_telemetry <= set(v["telemetry"].keys())
        assert v["telemetry"]["latency_measured"] is False
        assert v["telemetry"]["latency_ms"] is None

        # Verified real on-disk modules + exact LOC > 0
        assert len(v["verified_modules"]) >= 2
        assert all(m["exists"] is True and m["line_count"] > 0 for m in v["verified_modules"]), v["verified_modules"]
        assert v["verified_loc_total"] == sum(m["line_count"] for m in v["verified_modules"])
        assert v["verified_loc_total"] > 0

    # live_order_capable is True ONLY for hyperliquid_testnet when mainnet is disarmed
    capable = [v["id"] for v in venues if v["live_order_capable"] is True]
    assert capable == ["hyperliquid_testnet"]

    # Verified vs unverified fee schedule honesty
    assert by_id["deribit"]["telemetry"]["fee_verified"] is True
    assert by_id["icmarkets"]["telemetry"]["fee_verified"] is True
    assert by_id["hyperliquid_testnet"]["telemetry"]["fee_verified"] is False
    assert by_id["binance"]["telemetry"]["fee_verified"] is False
    assert by_id["bybit"]["telemetry"]["fee_verified"] is False
    assert by_id["okx"]["telemetry"]["fee_verified"] is False

    # Summary checks
    summary = payload["summary"]
    assert summary["total_venues"] == 11
    assert summary["verified_adapter_venues"] == 11
    assert summary["total_verified_loc"] > 20000
    assert summary["live_execution_venues"] == 1
    assert summary["mainnet_armed"] is False
    assert summary["ccxt_indexed_count"] >= 100
    assert summary["active_spread_routes"] == 0

    # Constellation overlay covers all 10 constellation IDs
    overlay = payload["constellation_overlay"]
    assert set(overlay.keys()) == set(EXPECTED_CONSTELLATION_IDS)
    assert set(overlay["hyperliquid"]["venue_ids"]) == {"hyperliquid_testnet", "hyperliquid_mainnet"}
    for cid, ov in overlay.items():
        assert ov["topology_side"] in ("left", "right")
        assert set(ov["pipeline"].keys()) == set(required_layers)
        assert ov["verified_loc_total"] > 0


# --------------------------------------------------------------------------- 3. Live merging & dirty inputs
def test_venue_connectivity_merges_live_inputs_and_handles_dirty_values():
    cvm = {
        "venues": [
            {
                "venue": "hyperliquid",
                "coins": 148,
                "has_data": True,
                "fresh": True,
                "stale": False,
                "connected": True,
                "age_s": 14.2,
                "latency_ms": 12.6,
            },
            {
                "venue": "binance",
                "coins": 95,
                "has_data": True,
                "fresh": True,
                "stale": False,
                "connected": True,
                "age_s": 22.8,
                "latency_ms": float("nan"),  # rejected fail-closed
            },
            {
                "venue": "bybit",
                "coins": 40,
                "has_data": True,
                "fresh": False,
                "stale": True,
                "connected": False,
                "age_s": 9999.0,
            },
        ],
        "spreads": [
            {"coin": "ETH", "long_venue": "binance", "short_venue": "hyperliquid", "ann_spread": 0.16},
            {"coin": "BTC", "long_venue": "binance", "short_venue": "hyperliquid", "ann_spread": 0.09},
        ],
    }
    accounts = {
        "items": [
            {"key": "hl_main", "status": "connected"},
            {"key": "hl_agent", "status": "connected"},
            {"key": "binance", "status": "demo"},
            {"key": "okx", "status": "not set up"},
        ]
    }
    clock = {"measured": True, "skew_s": -0.34}
    stops = {
        "testnet": {"resting": [{"coin": "BTC"}, {"coin": "ETH"}]},
        "mainnet": {"resting": [{"coin": "SOL"}]},
    }
    intafaced_mm = {
        "ready_modules": 9,
        "total_modules": 9,
        "pilot_envelope": {"hard_cap_usd": 5000.0},
    }
    # String "true" for mainnet_armed MUST stay False (fail-closed!)
    desk_disarmed = {
        "mainnet_armed": "true",
        "testnet_runner": "hl_core",
        "live": {"ok": True},
        "engine": {"status": "ok"},
        "mainnet_readiness": {"green": 8, "total": 10},
        "ccxt_indexed_count": 116,
    }

    res = build_venue_connectivity_payload(
        root=ROOT,
        cross_venue_matrix=cvm,
        accounts_data=accounts,
        clock_data=clock,
        stops_data=stops,
        intafaced_mm=intafaced_mm,
        desk_summary=desk_disarmed,
        now=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc),  # Sunday noon NY -> FX closed
    )
    assert json.dumps(res, allow_nan=False)

    by_id = {v["id"]: v for v in res["venues"]}
    assert res["summary"]["mainnet_armed"] is False
    assert res["summary"]["live_execution_venues"] == 1
    assert res["summary"]["live_data_feeds"] == 3  # HL testnet, HL mainnet, Binance
    assert res["summary"]["active_spread_routes"] == 2
    assert res["summary"]["ccxt_indexed_count"] == 116

    assert by_id["hyperliquid_testnet"]["telemetry"]["coins"] == 148
    assert by_id["hyperliquid_testnet"]["telemetry"]["feed_fresh"] is True
    assert by_id["hyperliquid_testnet"]["telemetry"]["latency_measured"] is True
    assert by_id["hyperliquid_testnet"]["telemetry"]["latency_ms"] == pytest.approx(12.6)
    assert by_id["hyperliquid_testnet"]["telemetry"]["clock_skew_s"] == pytest.approx(-0.34)
    assert by_id["hyperliquid_testnet"]["telemetry"]["resting_stops"] == 2

    assert by_id["hyperliquid_mainnet"]["live_order_capable"] is False
    assert by_id["hyperliquid_mainnet"]["pipeline"]["auth_custody"]["state"] == "READY"
    assert by_id["hyperliquid_mainnet"]["telemetry"]["resting_stops"] == 1
    assert by_id["hyperliquid_mainnet"]["telemetry"]["cap_usd"] == pytest.approx(5000.0)

    assert by_id["binance"]["pipeline"]["data_feed"]["state"] == "LIVE"
    assert by_id["binance"]["pipeline"]["auth_custody"]["state"] == "STAGED"
    assert by_id["binance"]["telemetry"]["latency_measured"] is False
    assert by_id["binance"]["telemetry"]["latency_ms"] is None

    assert by_id["bybit"]["pipeline"]["data_feed"]["state"] == "DEGRADED"
    assert by_id["icmarkets"]["telemetry"]["market_open"] is False

    # Explicit strict boolean True arms mainnet pilot
    armed_res = build_venue_connectivity_payload(
        root=ROOT,
        desk_summary={"mainnet_armed": True, "cap_usd": 5000.0},
    )
    assert armed_res["summary"]["mainnet_armed"] is True
    assert armed_res["summary"]["live_execution_venues"] == 2
    armed_mn = next(v for v in armed_res["venues"] if v["id"] == "hyperliquid_mainnet")
    assert armed_mn["live_order_capable"] is True
    assert armed_mn["pipeline"]["execution_path"]["state"] == "LIVE"

    # Active cap reads state/mainnet/config.json ($30k) instead of falling back to HARD_CAP_USD ($250k)
    cfg_root = ROOT
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        from pathlib import Path as _P
        troot = _P(td)
        (troot / "state" / "mainnet").mkdir(parents=True, exist_ok=True)
        (troot / "state" / "mainnet" / "config.json").write_text(json.dumps({"cap_usd": 30_000.0}), encoding="utf-8")
        vc_30k = build_venue_connectivity_payload(
            root=troot,
            intafaced_mm={"pilot_envelope": {"hard_cap_usd": 250_000.0}},
        )
        mn_30k = next(v for v in vc_30k["venues"] if v["id"] == "hyperliquid_mainnet")
        assert mn_30k["telemetry"]["cap_usd"] == pytest.approx(30_000.0)
        assert any("active cap $30,000 (code ceiling $250,000)" in g for g in mn_30k["risk_guardrails"])

        # Without config.json, default active cap is $5,000 (never the $250k code ceiling)
        (troot / "state" / "mainnet" / "config.json").unlink()
        vc_def = build_venue_connectivity_payload(
            root=troot,
            intafaced_mm={"pilot_envelope": {"hard_cap_usd": 250_000.0}},
        )
        mn_def = next(v for v in vc_def["venues"] if v["id"] == "hyperliquid_mainnet")
        assert mn_def["telemetry"]["cap_usd"] == pytest.approx(5_000.0)
        assert any("active cap $5,000 (code ceiling $250,000)" in g for g in mn_def["risk_guardrails"])


# --------------------------------------------------------------------------- 4. Address & secret scrubbing
def test_venue_connectivity_scrubs_raw_addresses_and_secrets():
    raw_addr = "0x1234567890abcdef1234567890abcdef1234abcd"
    raw_priv = "0x" + "ab" * 32
    raw_bearer = "Bearer super_secret_token_value_123456"
    raw_sk = "sk-live-abcdefghijklmnopqrstuvwxyz12345"

    res = build_venue_connectivity_payload(
        root=ROOT,
        desk_summary={
            "testnet_runner": f"wallet {raw_addr} {raw_bearer} {raw_sk}",
            "engine": {"status": f"key {raw_priv} addr {raw_addr}"},
            "private_key": raw_priv,
            "api_key": raw_sk,
        },
        cross_venue_matrix={
            "venues": [
                {
                    "venue": "hyperliquid",
                    "coins": 12,
                    "fresh": True,
                    "connected": True,
                    "stale": False,
                    "secret": "should-never-appear",
                }
            ]
        },
    )
    dumped_ascii = json.dumps(res, allow_nan=False)
    dumped = json.dumps(res, allow_nan=False, ensure_ascii=False)
    assert dumped_ascii

    # Raw 40-hex EVM address MUST be shortened (0x1234…abcd) and never appear in full
    assert raw_addr not in dumped
    assert "0x1234…abcd" in dumped
    assert not re.search(r"0x[0-9a-fA-F]{40}\b", dumped)

    # Zero raw secret material survives
    assert raw_priv not in dumped
    assert raw_bearer not in dumped
    assert raw_sk not in dumped
    assert "should-never-appear" not in dumped
    assert "[REDACTED]" in dumped


# --------------------------------------------------------------------------- 5. JS syntax & strict CSP audit
@pytest.mark.parametrize("js_path", [VH_JS, VIZ_JS])
def test_js_passes_node_syntax_check_and_strict_csp_audit(js_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    proc = subprocess.run(
        [node, "--check", str(js_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr

    text = js_path.read_text(encoding="utf-8")
    low = text.lower()
    assert text.strip()

    # Zero external URLs, CDNs, network calls, or unsafe dynamic execution
    for forbidden in (
        "http://",
        "https://",
        "cdn",
        "eval(",
        "new function",
        "fetch(",
        "xmlhttprequest",
        "websocket",
        "eventsource",
        "sendbeacon",
        "outerhtml",
        "document.write",
        "insertadjacenthtml",
        "<script",
        "javascript:",
        "@import",
    ):
        assert forbidden not in low, f"forbidden token {forbidden!r} in {js_path.name}"

    proto_rel = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
    assert not proto_rel, f"protocol-relative URLs in {js_path.name}: {proto_rel}"

    inline_handlers = re.findall(r"\bon[a-z]+\s*=", low)
    assert not inline_handlers, f"inline event handler pattern in {js_path.name}: {inline_handlers}"


# --------------------------------------------------------------------------- 6. Node VM tests for venue_hub.js
def test_venue_hub_node_vm_mount_filter_select_and_compact_grid():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    payload = build_venue_connectivity_payload(
        root=ROOT,
        cross_venue_matrix={
            "venues": [
                {"venue": "hyperliquid", "coins": 120, "fresh": True, "connected": True, "stale": False, "age_s": 10.0},
            ],
            "spreads": [{"coin": "ETH", "long_venue": "binance", "short_venue": "hyperliquid", "ann_spread": 0.14}],
        },
        desk_summary={"mainnet_armed": False, "live": {"ok": True}},
    )

    runner = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));

const sandbox = {
  Math, Number, Array, Object, Map, Set, WeakMap, String, Boolean, Date, RegExp, Error,
  isFinite, isNaN, parseInt, parseFloat,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox, { filename: "venue_hub.js" });

const VH = sandbox.window.ApexVenueHub;
if (!VH || sandbox.globalThis.ApexVenueHub !== VH) {
  throw new Error("ApexVenueHub missing on window/globalThis");
}
const cjs = require(process.argv[1]);
if (!cjs || typeof cjs.mountVenueHub !== "function" || typeof cjs.renderCompactVenueGrid !== "function") {
  throw new Error("CommonJS export incomplete");
}

function makeContainer() {
  const listeners = {};
  return {
    innerHTML: "",
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener(name, fn) {
      if (!listeners[name]) return;
      listeners[name] = listeners[name].filter((f) => f !== fn);
    },
    _emit(name, ev) {
      for (const fn of (listeners[name] || []).slice()) fn(ev);
    },
    _listeners: listeners,
  };
}

function makeTarget(attrName, attrVal) {
  return {
    getAttribute(k) { return k === attrName ? attrVal : null; },
    parentElement: null,
  };
}

const el = makeContainer();
const selectedEvents = [];
const filterEvents = [];
const ctrl1 = VH.mountVenueHub(el, payload, {
  onSelect: (id) => selectedEvents.push(id),
  onFilter: (f) => filterEvents.push(f),
});
const initialHtml = el.innerHTML;
const initState = ctrl1.getState();

// Click filter chip CEX
el._emit("click", { target: makeTarget("data-vh-filter", "CEX") });
const cexHtml = el.innerHTML;
const cexState = ctrl1.getState();

// Click select venue card okx
el._emit("click", { target: makeTarget("data-vh-select", "okx") });
const okxHtml = el.innerHTML;
const okxState = ctrl1.getState();

// Programmatic selectVenue + setState + update
ctrl1.setState({ filter: "ALL" });
ctrl1.selectVenue("deribit");
const deribitState = ctrl1.getState();
const deribitHtml = el.innerHTML;
ctrl1.update(payload);

// Remounting on same container must clean up prior listeners via WeakMap
const ctrl2 = VH.mountVenueHub(el, payload);
const listenerCountsAfterRemount = Object.fromEntries(
  Object.entries(el._listeners).map(([k, v]) => [k, v.length])
);
ctrl2.destroy();
const listenersCleaned = Object.values(el._listeners).every((arr) => arr.length === 0);

// Compact venue grid + empty state
const compactHtml = VH.renderCompactVenueGrid(payload, { mainnet_armed: false, live: { ok: true } });
const compactEmptyHtml = VH.renderCompactVenueGrid(null, null);

process.stdout.write(JSON.stringify({
  initialHtml,
  initState,
  cexHtml,
  cexState,
  okxHtml,
  okxState,
  deribitState,
  deribitHtml,
  selectedEvents,
  filterEvents,
  listenerCountsAfterRemount,
  listenersCleaned,
  compactHtml,
  compactEmptyHtml,
}));
"""
    proc = subprocess.run(
        [node, "-e", runner, str(VH_JS)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    init_html = out["initialHtml"]
    assert "<svg" in init_html
    assert "01 · DATA FEED" in init_html
    assert "04 · EXECUTION PATH" in init_html
    for fid in ("ALL", "ACTIVE", "CEX", "OPTIONS_MACRO", "DEFI_MEV"):
        assert f'data-vh-filter="{fid}"' in init_html
    for vid in EXPECTED_VENUE_IDS:
        assert f'data-vh-select="{vid}"' in init_html
    assert "UNVERIFIED" in init_html
    assert "Next Promotion Step" in init_html
    assert "#/trade/testnet" in init_html

    # Filtering to CEX narrows visible cards and keeps inspector valid
    assert out["cexState"]["filter"] == "CEX"
    assert 'data-vh-select="binance"' in out["cexHtml"]
    assert 'data-vh-select="bybit"' in out["cexHtml"]
    assert 'data-vh-select="okx"' in out["cexHtml"]
    assert 'data-vh-select="icmarkets"' not in out["cexHtml"]

    # Clicking card selects okx in inspector
    assert out["okxState"]["selectedId"] == "okx"
    assert 'data-vh-selected="okx"' in out["okxHtml"]
    assert "apex/desk/cex_adapters.py" in out["okxHtml"]
    assert "#/markets/arb" in out["okxHtml"]

    # Programmatic selection of deribit shows verified fee badge + options route
    assert out["deribitState"]["selectedId"] == "deribit"
    assert "#/markets/options" in out["deribitHtml"]
    assert "apex/options/vol_surface_tail_hedge.py" in out["deribitHtml"]

    assert out["filterEvents"] == ["CEX"]
    assert out["selectedEvents"] == ["okx", "deribit"]
    assert out["listenerCountsAfterRemount"]["click"] == 1
    assert out["listenersCleaned"] is True

    # Compact Overview Grid invariants
    compact = out["compactHtml"]
    assert "#/treasury/venues" in compact
    assert "data-act=" not in compact
    assert "D·A·K·E" in compact
    assert "Hyperliquid Testnet" in compact
    assert "data-act=" not in out["compactEmptyHtml"]
    assert "#/treasury/venues" in out["compactEmptyHtml"]


def test_venue_hub_adversarial_xss_escaping():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    xss_script = '<script>alert("xss")</script>'
    xss_img = '<img src=x onerror=alert(1)>'
    xss_attr = '" onmouseover="alert(2)" data-x="'

    malicious_payload = build_venue_connectivity_payload(root=ROOT)
    v0 = malicious_payload["venues"][0]
    v0["label"] = f"HL {xss_script} {xss_attr}"
    v0["role"] = f"Role {xss_img}"
    v0["headline_status"] = f"LIVE {xss_script}"
    v0["next_promotion_step"] = f"Step {xss_img} {xss_script}"
    v0["deep_link"] = "javascript:alert(1)"
    v0["risk_guardrails"].append(f"Guard {xss_img}")
    v0["verified_modules"][0]["path"] = f"apex/{xss_script}.py"

    runner = r"""
const fs = require("fs");
const VH = require(process.argv[1]);
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const hubHtml = VH.renderVenueHub(payload, { filter: "ALL", selectedId: payload.venues[0].id });
const compactHtml = VH.renderCompactVenueGrid(payload, { mainnet_armed: false });
process.stdout.write(JSON.stringify({ hubHtml, compactHtml }));
"""
    proc = subprocess.run(
        [node, "-e", runner, str(VH_JS)],
        input=json.dumps(malicious_payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)

    for html in (res["hubHtml"], res["compactHtml"]):
        parser = _HtmlAuditParser()
        parser.feed(html)
        assert "script" not in parser.tags
        assert "img" not in parser.tags
        assert "iframe" not in parser.tags
        assert not any(attr.startswith("on") for _, attr, _ in parser.attrs), parser.attrs
        assert not any("javascript:" in val.lower() for _, _, val in parser.attrs), parser.attrs
        assert "data-act=" not in html
        assert "&lt;script&gt;" in html
    assert "#/treasury/venues" in res["hubHtml"]


# --------------------------------------------------------------------------- 7. Redesigned 3-Tier Constellation
def test_constellation_3_tier_topology_zero_collisions_and_click_selection():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    vc_payload = build_venue_connectivity_payload(root=ROOT)
    constellation = build_venue_constellation()
    constellation["constellation_overlay"] = vc_payload["constellation_overlay"]

    runner = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");
const data = JSON.parse(fs.readFileSync(0, "utf8"));

function makeMockCanvas(cssW, cssH) {
  const ops = [];
  const texts = [];
  const listeners = {};
  const mockGrad = { addColorStop() {} };
  const ctx = {
    setTransform() {},
    save() { ops.push("save"); },
    restore() { ops.push("restore"); },
    clearRect() { ops.push("clearRect"); },
    fillRect() { ops.push("fillRect"); },
    strokeRect() { ops.push("strokeRect"); },
    beginPath() {},
    closePath() {},
    moveTo() {},
    lineTo() {},
    quadraticCurveTo() { ops.push("quadCurve"); },
    arc() { ops.push("arc"); },
    ellipse() { ops.push("ellipse"); },
    fill() { ops.push("fill"); },
    stroke() { ops.push("stroke"); },
    setLineDash() {},
    fillText(t) { texts.push(String(t)); },
    measureText(t) { return { width: String(t).length * 6.5 }; },
    createLinearGradient() { return mockGrad; },
    createRadialGradient() { return mockGrad; },
  };
  return {
    nodeType: 1,
    width: cssW,
    height: cssH,
    style: {},
    getBoundingClientRect() { return { left: 0, top: 0, width: cssW, height: cssH }; },
    getContext(kind) { return kind === "2d" ? ctx : null; },
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener(name, fn) {
      if (!listeners[name]) return;
      listeners[name] = listeners[name].filter((f) => f !== fn);
    },
    _emit(name, ev) {
      for (const fn of (listeners[name] || []).slice()) fn(ev);
    },
    _ops: ops,
    _texts: texts,
    _listeners: listeners,
  };
}

const sandbox = {
  Math, Number, Array, Object, Map, Set, String, Boolean, Date, RegExp, Error,
  isFinite, isNaN, parseInt, parseFloat,
  devicePixelRatio: 2,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox, { filename: "cockpit_viz.js" });

const AC = sandbox.window.ApexCockpit;
const widths = [320, 760, 960, 1400];
const reports = [];

for (const w of widths) {
  const h = w === 1400 ? 460 : 420;
  const cv = makeMockCanvas(w, h);
  const clicked = [];
  const ctrl = AC.renderVenueConstellation(cv, data, {
    width: w,
    height: h,
    onSelect: (id) => clicked.push(id),
  });
  const st = ctrl.getState();
  const layout = st.layout;

  // Test clicking the Hyperliquid right-column card and the center hub
  const hl = layout.nodes.find((n) => n.id === "hyperliquid");
  const bin = layout.nodes.find((n) => n.id === "binance");
  cv._emit("click", { clientX: hl.rect.x + hl.rect.w / 2, clientY: hl.rect.y + hl.rect.h / 2 });
  cv._emit("click", { clientX: bin.rect.x + 8, clientY: bin.rect.y + 8 });
  const selectedAfterClick = ctrl.getState().selectedId;

  ctrl.setSelected("intafaced");
  const selectedAfterApi = ctrl.getState().selectedId;
  ctrl.destroy();

  const listenersCleaned = Object.values(cv._listeners).every((arr) => arr.length === 0);

  reports.push({
    w,
    h,
    hasQuadCurve: cv._ops.includes("quadCurve"),
    hasCore: cv._texts.includes("APEX") && cv._texts.includes("INTAFACED") && cv._texts.includes("CORE"),
    hasTopBus: cv._texts.some((t) => t.includes("DATA & CLOCK")),
    hasBotBus: cv._texts.some((t) => t.includes("OMS")),
    hubRect: layout.hub.rect,
    buses: layout.buses,
    nodes: layout.nodes.map((n) => ({ id: n.id, side: n.side, rect: n.rect })),
    clicked,
    selectedAfterClick,
    selectedAfterApi,
    listenersCleaned,
  });
}

process.stdout.write(JSON.stringify(reports));
"""
    proc = subprocess.run(
        [node, "-e", runner, str(VIZ_JS)],
        input=json.dumps(constellation),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    reports = json.loads(proc.stdout)
    assert len(reports) == 4

    def _rects_overlap(a: dict, b: dict) -> bool:
        return not (
            a["x"] + a["w"] <= b["x"]
            or b["x"] + b["w"] <= a["x"]
            or a["y"] + a["h"] <= b["y"]
            or b["y"] + b["h"] <= a["y"]
        )

    for rep in reports:
        w, h = rep["w"], rep["h"]
        assert rep["hasQuadCurve"] is True
        assert rep["hasCore"] is True
        assert rep["hasTopBus"] is True
        assert rep["hasBotBus"] is True
        assert rep["clicked"] == ["hyperliquid", "binance"]
        assert rep["selectedAfterClick"] == "binance"
        assert rep["selectedAfterApi"] == "intafaced"
        assert rep["listenersCleaned"] is True

        hub_r = rep["hubRect"]
        all_boxes = [
            ("top_bus", rep["buses"]["top"]),
            ("bot_bus", rep["buses"]["bottom"]),
        ]
        for n in rep["nodes"]:
            r = n["rect"]
            # Strictly inside canvas bounds (zero clipping)
            assert 0 <= r["x"] and r["x"] + r["w"] <= w, f"clipped X at W={w}: {n}"
            assert 0 <= r["y"] and r["y"] + r["h"] <= h, f"clipped Y at W={w}: {n}"
            assert r["w"] > 60 and r["h"] >= 34

            if n["side"] == "left":
                assert r["x"] + r["w"] < hub_r["x"], f"left card overlaps spine at W={w}: {n}"
            elif n["side"] == "right":
                assert r["x"] > hub_r["x"] + hub_r["w"], f"right card overlaps spine at W={w}: {n}"
            all_boxes.append((n["id"], r))

        # Zero pairwise overlaps across every card, hub, and spine bus
        for i in range(len(all_boxes)):
            for j in range(i + 1, len(all_boxes)):
                id_a, ra = all_boxes[i]
                id_b, rb = all_boxes[j]
                assert not _rects_overlap(ra, rb), f"overlap between {id_a} and {id_b} at W={w}: {ra} vs {rb}"
