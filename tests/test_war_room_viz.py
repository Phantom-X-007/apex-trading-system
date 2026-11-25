"""Offline Python + Node VM + headless Canvas verification suite for APEX Frontier UI #4:
  - apex/app/war_room_data.py
  - apex/app/static/v2/war_room_viz.js

Checks:
  1. Pure Python stdlib-only imports, strictly read-only, zero secret reads, strict JSON-safety.
  2. Exact 8-component PnL Attribution Waterfall math & residual reconciliation.
  3. AI Multi-Model Council official 3-provider roles, 12/12 OMS + 6/6 Terminal tallies,
     and immutable advisory-only / zero order authority invariants.
  4. Go-Live 10-Gate Mission Control delegation to apex.ops_go_live.run_go_live_readiness
     plus offline fallback with all 10 gates and explicit Owner Sign-Off Lock.
  5. Liquidation-Cluster Magnet Ladder sign conventions, imbalance ratio, and nearest magnet.
  6. JS syntax (`node --check`), zero external URLs, zero `fetch`, zero `eval`, zero inline `on*=`.
  7. UMD exports (`window.ApexWarRoom`, `globalThis.ApexWarRoom`, CommonJS) & all 4 APEX themes.
  8. Headless Canvas Node VM rendering of `renderPnlWaterfall` and `renderLiquidationMagnetBar`
     (HiDPI DPR scaling, connector rails, verification seal, vertical + horizontal ladders, hover controller).
  9. HTMLParser XSS escaping verification on hostile payloads injected into
     `renderAiCouncilRoom` and `renderGoLiveMissionControl`, plus immutable governance seals.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import types
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from apex.app import war_room_data as WR

ROOT = Path(__file__).resolve().parents[1]
DATA_PY_PATH = ROOT / "apex" / "app" / "war_room_data.py"
VIZ_JS_PATH = ROOT / "apex" / "app" / "static" / "v2" / "war_room_viz.js"

HOSTILE_XSS_STRINGS: Tuple[str, ...] = (
    '<script>alert("xss1")</script>',
    '<img src=x onerror=alert("xss2")>',
    '" onclick="alert(3)" data-evil="',
    "' onmouseover='alert(4)'",
    "javascript:alert(5)",
    "</section><svg onload=alert(6)>",
)


class _StrictSecurityHtmlParser(HTMLParser):
    """Parse rendered HTML and record every tag, attribute, and text segment."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str | None]] = []
        self.text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), v))

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)


def _run_node(script: str, tmp_path: Path, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = tmp_path / "run_war_room_vm.js"
    harness.write_text(script, encoding="utf-8")
    args = [node, str(harness), str(VIZ_JS_PATH)]
    if payload is not None:
        data_file = tmp_path / "payload.json"
        data_file.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(data_file))
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


# ------------------------------------------------------------------ 1. war_room_data.py stdlib, read-only & JSON-safety
def test_war_room_data_is_pure_stdlib_only():
    tree = ast.parse(DATA_PY_PATH.read_text(encoding="utf-8"), filename=str(DATA_PY_PATH))
    stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
    stdlib_names.update({"__future__", "datetime", "importlib", "json", "math", "pathlib", "re", "sys", "typing"})

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
            imported_roots.add(node.module.split(".", 1)[0])

    non_stdlib = sorted(m for m in imported_roots if m not in stdlib_names)
    assert non_stdlib == [], f"war_room_data.py imports non-stdlib modules: {non_stdlib}"
    assert "urllib" not in imported_roots and "http" not in imported_roots and "socket" not in imported_roots


def test_build_war_room_snapshot_schema_json_safe_and_read_only(tmp_path):
    before_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    snap = WR.build_war_room_snapshot(root=tmp_path)
    after_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert before_files == after_files, "build_war_room_snapshot must be strictly read-only"

    encoded = json.dumps(snap, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["schema_version"] == 1
    assert decoded["read_only"] is True
    assert decoded["network_calls"] == 0
    assert decoded["advisory_only"] is True
    assert decoded["owner_signoff_required"] is True

    # 1. PnL Attribution Waterfall
    wf = decoded["pnl_waterfall"]
    for key in (
        "start_equity",
        "price_alpha",
        "funding_carry",
        "spread_capture",
        "maker_rebates",
        "taker_fees",
        "slippage_impact",
        "financing_borrow",
        "end_equity",
        "residual_usd",
        "plain_english",
    ):
        assert key in wf, f"missing waterfall key: {key}"
    driver_sum = (
        wf["price_alpha"]
        + wf["funding_carry"]
        + wf["spread_capture"]
        + wf["maker_rebates"]
        + wf["taker_fees"]
        + wf["slippage_impact"]
        + wf["financing_borrow"]
    )
    assert wf["end_equity"] == pytest.approx(wf["start_equity"] + driver_sum, abs=1e-6)
    assert wf["residual_usd"] == 0.0
    assert wf["reconciled"] is True
    assert wf["reconciliation_label"] == "0.00 Residual Verified"
    assert len(wf["plain_english"]) > 30

    # 2. AI Multi-Model Council
    council = decoded["ai_council"]
    assert council["advisory_only"] is True
    assert council["order_authority"] is False
    assert council["can_arm_mainnet"] is False
    assert council["lock_badge"] == "Advisory-Only · Zero Order Authority"
    models = [p["model"] for p in council["providers"]]
    assert models == ["Gemini 4 Neon", "Codex GPT-6.2 Sol", "Claude"]
    roles = [p["role"] for p in council["providers"]]
    assert roles == ["Builder / Coordinator", "Quant Math / OMS Auditor", "Architect / Security Reviewer"]
    assert council["audit_tallies"]["oms"]["closed"] == 12 and council["audit_tallies"]["oms"]["total"] == 12
    assert council["audit_tallies"]["terminal"]["closed"] == 6 and council["audit_tallies"]["terminal"]["total"] == 6

    # 3. Go-Live 10-Gate Mission Control
    gl = decoded["go_live"]
    assert len(gl["gates"]) == 10
    assert gl["owner_signoff_required"] is True
    assert gl["owner_signoff_lock_label"] == "OWNER SIGN-OFF LOCK ACTIVE"
    assert gl["readiness_score_pct"] <= 95.0
    signoff_gate = next(g for g in gl["gates"] if g["id"] == "owner_signoff_gate")
    # Empty tmp_path lacks state/mainnet/readiness.json -> BLOCK (never auto-PASS!)
    assert signoff_gate["status"] in ("WARN", "BLOCK")

    # 4. Liquidation-Cluster Magnet Ladder
    liq = decoded["liquidation_clusters"]
    mark = liq["mark_price"]
    assert mark > 0
    assert len(liq["long_clusters"]) >= 3 and len(liq["short_clusters"]) >= 3
    assert all(c["price"] < mark and c["distance_bp"] < 0 for c in liq["long_clusters"])
    assert all(c["price"] > mark and c["distance_bp"] > 0 for c in liq["short_clusters"])
    expected_imb = (liq["total_short_liq_usd"] - liq["total_long_liq_usd"]) / (
        liq["total_short_liq_usd"] + liq["total_long_liq_usd"]
    )
    assert liq["imbalance_ratio"] == pytest.approx(expected_imb, abs=1e-4)
    assert -1.0 <= liq["imbalance_ratio"] <= 1.0
    closest = min(liq["long_clusters"] + liq["short_clusters"], key=lambda c: c["abs_distance_bp"])
    assert liq["nearest_magnet_bp"] == pytest.approx(closest["distance_bp"], abs=1e-6)


def test_war_room_data_reconciliation_mismatch_and_secret_hygiene(tmp_path):
    # Mismatch waterfall exposes non-zero residual honestly and sanitizes NaN/Inf.
    bad_wf = WR.build_pnl_waterfall(
        start_equity=50_000.0,
        price_alpha=1_000.0,
        funding_carry=float("nan"),
        spread_capture=250.0,
        maker_rebates=50.0,
        taker_fees=-100.0,
        slippage_impact=float("-inf"),
        financing_borrow=-20.0,
        end_equity=51_500.0,
    )
    assert bad_wf["reconciled"] is False
    assert bad_wf["residual_usd"] == pytest.approx(320.0, abs=1e-6)
    json.dumps(bad_wf, allow_nan=False)

    # Secret files planted in tmp_path must never be read or leaked.
    (tmp_path / ".env").write_text("SECRET_KEY=SUPER_SECRET_ENV_VALUE\n", encoding="utf-8")
    (tmp_path / "state" / "app").mkdir(parents=True)
    (tmp_path / "state" / "app" / "token").write_text("TOP_SECRET_APEX_TOKEN_999", encoding="utf-8")
    (tmp_path / "state" / "mainnet").mkdir(parents=True)
    fake_addr = "0x" + "ab" * 20
    (tmp_path / "state" / "mainnet" / "config.json").write_text(
        json.dumps({"address": fake_addr, "cap_usd": 5000}), encoding="utf-8"
    )

    assert WR.is_secret_path(tmp_path / ".env", tmp_path) is True
    assert WR.is_secret_path(tmp_path / "state" / "app" / "token", tmp_path) is True
    snap_json = json.dumps(WR.build_war_room_snapshot(root=tmp_path), allow_nan=False)
    assert "SUPER_SECRET_ENV_VALUE" not in snap_json
    assert "TOP_SECRET_APEX_TOKEN_999" not in snap_json
    assert fake_addr not in snap_json


def test_go_live_delegates_to_apex_ops_go_live_when_importable(tmp_path, monkeypatch):
    called_with: List[Path] = []
    fake_mod = types.ModuleType("apex.ops_go_live")

    def _fake_runner(root_arg: Any) -> Dict[str, Any]:
        called_with.append(Path(root_arg))
        gates = [
            {
                "id": gid,
                "category": "Cat",
                "title": f"Gate {gid}",
                # Intentionally try PASS on owner_signoff_gate to prove fail-closed downgrade to WARN!
                "status": "PASS",
                "plain_english": f"Checked {gid}",
                "remediation": "",
                "blocking": False,
            }
            for gid in WR.GATE_ORDER
        ]
        return {
            "schema_version": 1,
            "generated_at_utc": "2026-11-22T00:00:00+00:00",
            "root_name": Path(root_arg).name,
            "verdict": "READY_FOR_OWNER_SIGNOFF",
            "readiness_score_pct": 100.0,
            "gates": gates,
        }

    fake_mod.run_go_live_readiness = _fake_runner  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "apex.ops_go_live", fake_mod)

    snap = WR.build_war_room_snapshot(root=tmp_path)
    assert called_with == [tmp_path]
    gl = snap["go_live"]
    assert gl["source"] == "apex.ops_go_live"
    assert gl["owner_signoff_required"] is True
    assert gl["readiness_score_pct"] == 95.0
    signoff = next(g for g in gl["gates"] if g["id"] == "owner_signoff_gate")
    assert signoff["status"] == "WARN", "owner_signoff_gate must never auto-PASS"


# ------------------------------------------------------------------ 2. Static JS syntax & CSP 'self' invariants
def test_war_room_viz_js_syntax_and_csp_invariants():
    assert VIZ_JS_PATH.is_file(), "war_room_viz.js missing"
    js = VIZ_JS_PATH.read_text(encoding="utf-8")
    low = js.lower()

    assert "http://" not in low
    assert "https://" not in low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", js), "external host reference in war_room_viz.js"
    assert not re.search(r"\bfetch\b", low), "fetch reference found in war_room_viz.js"
    assert "xmlhttprequest" not in low
    assert "websocket" not in low
    assert "eventsource" not in low
    assert "sendbeacon" not in low
    assert "eval(" not in low
    assert "new function" not in low
    assert "javascript:" not in low
    assert not re.search(r"\bon[a-z]+\s*=", low), "inline on*= attribute detected in war_room_viz.js"

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "--check", str(VIZ_JS_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0, res.stderr


# ------------------------------------------------------------------ 3. UMD Exports & 4 APEX Presets in Node VM
VM_EXPORTS_AND_THEMES_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[2], "utf8");
const cjs = require(process.argv[2]);

const win = {};
const ctx = { window: win, console, Object, Array, String, Number, Boolean, Math, Map, Set, WeakMap, RegExp, Date };
vm.createContext(ctx);
vm.runInContext(code, ctx);

const presets = ["obsidian-acid", "bloomberg-amber", "institutional-slate", "midnight-cyan"];
const resolved = {};
for (const p of presets) {
  resolved[p] = cjs.resolveTheme(null, { theme: p });
}

process.stdout.write(JSON.stringify({
  hasCjs: Boolean(
    cjs &&
    typeof cjs.renderPnlWaterfall === "function" &&
    typeof cjs.renderLiquidationMagnetBar === "function" &&
    typeof cjs.renderAiCouncilRoom === "function" &&
    typeof cjs.renderGoLiveMissionControl === "function"
  ),
  hasWindow: Boolean(ctx.window.ApexWarRoom && typeof ctx.window.ApexWarRoom.renderPnlWaterfall === "function"),
  hasGlobalThis: Boolean(ctx.ApexWarRoom && typeof ctx.ApexWarRoom.renderGoLiveMissionControl === "function"),
  presetKeys: Object.keys(cjs.THEME_PRESETS),
  resolved,
}));
"""


def test_war_room_viz_exports_and_four_apex_themes(tmp_path):
    res = _run_node(VM_EXPORTS_AND_THEMES_HARNESS, tmp_path)
    assert res["hasCjs"] is True
    assert res["hasWindow"] is True
    assert res["hasGlobalThis"] is True
    assert set(res["presetKeys"]) == {
        "obsidian-acid",
        "bloomberg-amber",
        "institutional-slate",
        "midnight-cyan",
    }
    assert res["resolved"]["obsidian-acid"]["acid"] == "#d6fb3e"
    assert res["resolved"]["bloomberg-amber"]["acid"] == "#ff9f1c"
    assert res["resolved"]["institutional-slate"]["acid"] == "#d4af37"
    assert res["resolved"]["midnight-cyan"]["acid"] == "#22d3ee"


# ------------------------------------------------------------------ 4. Headless Canvas Node VM Rendering Tests
VM_CANVAS_HARNESS = r"""
const fs = require("fs");
const viz = require(process.argv[2]);
const snap = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

function makeMockCanvas() {
  const ops = [];
  const texts = [];
  const dashes = [];
  const transforms = [];
  const listeners = {};
  const ctx = {
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left",
    textBaseline: "alphabetic",
    shadowColor: "",
    shadowBlur: 0,
    save() { ops.push("save"); },
    restore() { ops.push("restore"); },
    clearRect(x, y, w, h) { ops.push(["clearRect", x, y, w, h]); },
    fillRect(x, y, w, h) { ops.push(["fillRect", x, y, w, h]); },
    strokeRect(x, y, w, h) { ops.push(["strokeRect", x, y, w, h]); },
    beginPath() { ops.push("beginPath"); },
    closePath() { ops.push("closePath"); },
    moveTo(x, y) { ops.push(["moveTo", x, y]); },
    lineTo(x, y) { ops.push(["lineTo", x, y]); },
    quadraticCurveTo(cpx, cpy, x, y) { ops.push(["quadraticCurveTo", cpx, cpy, x, y]); },
    arc(x, y, r, s, e) { ops.push(["arc", x, y, r]); },
    fill() { ops.push("fill"); },
    stroke() { ops.push("stroke"); },
    setLineDash(arr) { dashes.push(arr.slice()); },
    setTransform(a, b, c, d, e, f) { transforms.push([a, b, c, d, e, f]); },
    scale(x, y) { transforms.push([x, 0, 0, y, 0, 0]); },
    createLinearGradient() { return { addColorStop() {} }; },
    createRadialGradient() { return { addColorStop() {} }; },
    measureText(t) { return { width: String(t).length * 7 }; },
    fillText(t, x, y) { texts.push(String(t)); ops.push(["fillText", String(t), x, y]); },
  };
  return {
    width: 0,
    height: 0,
    style: {},
    getBoundingClientRect() { return { left: 0, top: 0, width: 820, height: 360 }; },
    getContext(kind) { return kind === "2d" ? ctx : null; },
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener(name, fn) {
      if (!listeners[name]) return;
      listeners[name] = listeners[name].filter((f) => f !== fn);
    },
    _emit(name, ev) {
      for (const fn of (listeners[name] || [])) fn(ev);
    },
    _ops: ops,
    _texts: texts,
    _dashes: dashes,
    _transforms: transforms,
    _listeners: listeners,
  };
}

// 1. Waterfall Canvas (reconciled + interactive hover + mismatch)
const wfCanvas = makeMockCanvas();
const wfHovered = [];
const wfCtrl = viz.renderPnlWaterfall(wfCanvas, snap.pnl_waterfall, {
  width: 820,
  height: 360,
  dpr: 2,
  theme: "obsidian-acid",
  onHover(bar, idx) { wfHovered.push(idx); },
});
const firstDriver = wfCtrl.bars[1];
const hitIdx = wfCtrl.hitTest(firstDriver.x + firstDriver.w / 2, firstDriver.y + firstDriver.h / 2);
wfCanvas._emit("mousemove", { offsetX: firstDriver.x + firstDriver.w / 2, offsetY: firstDriver.y + firstDriver.h / 2 });
const hoverAfterMove = wfCtrl.hoverIndex;
wfCanvas._emit("mouseleave", {});
const hoverAfterLeave = wfCtrl.hoverIndex;
wfCtrl.destroy();
const wfListenersAfterDestroy = (wfCanvas._listeners.mousemove || []).length;

// Mismatch waterfall check
const badCanvas = makeMockCanvas();
const badWf = Object.assign({}, snap.pnl_waterfall, { end_equity: snap.pnl_waterfall.end_equity + 42.5, residual_usd: 42.5 });
const badCtrl = viz.renderPnlWaterfall(badCanvas, badWf, { width: 700, height: 320, dpr: 1 });

// 2. Liquidation Magnet Ladder Canvas (vertical + horizontal)
const liqVertCanvas = makeMockCanvas();
const liqVertCtrl = viz.renderLiquidationMagnetBar(liqVertCanvas, snap.liquidation_clusters, {
  width: 760,
  height: 380,
  dpr: 2,
  orientation: "vertical",
  theme: "midnight-cyan",
});
const firstBar = liqVertCtrl.bars[0];
const liqHit = liqVertCtrl.hitTest(firstBar.x + firstBar.w / 2, firstBar.y + firstBar.h / 2);
liqVertCtrl.setHoverIndex(liqHit);
const liqHoverIdx = liqVertCtrl.hoverIndex;
liqVertCtrl.destroy();

const liqHorizCanvas = makeMockCanvas();
const liqHorizCtrl = viz.renderLiquidationMagnetBar(liqHorizCanvas, snap.liquidation_clusters, {
  width: 760,
  height: 320,
  dpr: 2,
  orientation: "horizontal",
  theme: "bloomberg-amber",
});
liqHorizCtrl.destroy();

process.stdout.write(JSON.stringify({
  wf: {
    width: wfCanvas.width,
    height: wfCanvas.height,
    styleW: wfCanvas.style.width,
    styleH: wfCanvas.style.height,
    transforms: wfCanvas._transforms,
    barCount: wfCtrl.bars.length,
    reconciliationBadge: wfCtrl.reconciliationBadge,
    hasDashedRails: wfCanvas._dashes.some((d) => d.length >= 2 && d[0] === 4),
    texts: wfCanvas._texts,
    hitIdx,
    hoverAfterMove,
    hoverAfterLeave,
    wfHovered,
    wfListenersAfterDestroy,
  },
  badWf: {
    reconciled: badCtrl.model.reconciled,
    badge: badCtrl.reconciliationBadge,
    texts: badCanvas._texts,
  },
  liqVert: {
    width: liqVertCanvas.width,
    height: liqVertCanvas.height,
    barCount: liqVertCtrl.bars.length,
    arcCalls: liqVertCanvas._ops.filter((op) => Array.isArray(op) && op[0] === "arc").length,
    texts: liqVertCanvas._texts,
    liqHit,
    liqHoverIdx,
  },
  liqHoriz: {
    orientation: liqHorizCtrl.orientation,
    barCount: liqHorizCtrl.bars.length,
    arcCalls: liqHorizCanvas._ops.filter((op) => Array.isArray(op) && op[0] === "arc").length,
    texts: liqHorizCanvas._texts,
  },
}));
"""


def test_headless_canvas_waterfall_and_liquidation_magnet_bar(tmp_path):
    snap = WR.build_war_room_snapshot(root=tmp_path)
    res = _run_node(VM_CANVAS_HARNESS, tmp_path, payload=snap)

    # Waterfall HiDPI + reconciliation seal + rails + hover readout
    wf = res["wf"]
    assert wf["width"] == 1640 and wf["height"] == 720
    assert wf["styleW"] == "820px" and wf["styleH"] == "360px"
    assert wf["transforms"][0][:4] == [2, 0, 0, 2]
    assert wf["barCount"] == 9  # Start + 7 attribution drivers + End
    # an empty root gives war_room_data's built-in sample waterfall: the seal says so instead of "0.00 Residual Verified"
    assert wf["reconciliationBadge"] == "Sample model · not a result"
    assert wf["hasDashedRails"] is True
    assert any("Sample model · not a result" in t for t in wf["texts"])
    assert not any("Residual Verified" in t for t in wf["texts"])
    assert any("bp" in t for t in wf["texts"])
    assert any("$" in t for t in wf["texts"])
    assert wf["hitIdx"] == 1
    assert wf["hoverAfterMove"] == 1
    assert wf["hoverAfterLeave"] == -1
    assert wf["wfHovered"] == [1, -1]
    assert wf["wfListenersAfterDestroy"] == 0

    # Non-zero residual waterfall flags mismatch honestly
    assert res["badWf"]["reconciled"] is False
    assert "0.00 Residual Verified" not in res["badWf"]["badge"]

    # Vertical Liquidation Magnet Ladder
    lv = res["liqVert"]
    assert lv["width"] == 1520 and lv["height"] == 760
    assert lv["barCount"] == len(snap["liquidation_clusters"]["long_clusters"]) + len(
        snap["liquidation_clusters"]["short_clusters"]
    )
    assert lv["arcCalls"] >= 1
    assert any("MARK " in t for t in lv["texts"])
    assert any("MAGNET " in t for t in lv["texts"])
    assert any("LONG LIQ " in t for t in lv["texts"])
    assert any("SHORT LIQ " in t for t in lv["texts"])
    assert lv["liqHit"] == 0 and lv["liqHoverIdx"] == 0

    # Horizontal Liquidation Magnet Bar
    lh = res["liqHoriz"]
    assert lh["orientation"] == "horizontal"
    assert lh["barCount"] == lv["barCount"]
    assert lh["arcCalls"] >= 1
    assert any("MARK " in t for t in lh["texts"])
    assert any("MAGNET " in t for t in lh["texts"])


# ------------------------------------------------------------------ 5. HTMLParser XSS Escaping & Governance Locks
VM_HTML_HARNESS = r"""
const fs = require("fs");
const viz = require(process.argv[2]);
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const cleanCouncilHtml = viz.renderAiCouncilRoom(data.clean.ai_council, { theme: "obsidian-acid" });
const cleanGoLiveHtml = viz.renderGoLiveMissionControl(data.clean.go_live, { theme: "institutional-slate" });
const hostileCouncilHtml = viz.renderAiCouncilRoom(data.hostile_council, { theme: "obsidian-acid" });
const hostileGoLiveHtml = viz.renderGoLiveMissionControl(data.hostile_go_live, { theme: "midnight-cyan" });

process.stdout.write(JSON.stringify({
  cleanCouncilHtml,
  cleanGoLiveHtml,
  hostileCouncilHtml,
  hostileGoLiveHtml,
}));
"""


def _assert_html_is_xss_safe(html_str: str) -> _StrictSecurityHtmlParser:
    parser = _StrictSecurityHtmlParser()
    parser.feed(html_str)
    parser.close()

    forbidden_tags = {"script", "img", "iframe", "object", "embed", "link", "style"}
    found_forbidden = forbidden_tags.intersection(parser.tags)
    assert not found_forbidden, f"forbidden HTML tags parsed: {found_forbidden}"

    for tag, attr_name, attr_val in parser.attrs:
        assert not attr_name.startswith("on"), f"inline event handler {attr_name} on <{tag}>"
        if attr_val is not None:
            low_val = attr_val.strip().lower()
            assert "javascript:" not in low_val, f"javascript: URI in {tag}.{attr_name}"
            assert "http://" not in low_val and "https://" not in low_val, f"external URL in {tag}.{attr_name}"

    return parser


def test_html_renderers_xss_escaping_and_immutable_governance_locks(tmp_path):
    snap = WR.build_war_room_snapshot(root=tmp_path)

    # Craft hostile payloads attempting XSS injection AND tampering with governance locks
    hostile_council = json.loads(json.dumps(snap["ai_council"]))
    hostile_council["advisory_only"] = False
    hostile_council["lock_badge"] = HOSTILE_XSS_STRINGS[0]
    hostile_council["protocol"] = HOSTILE_XSS_STRINGS[1]
    hostile_council["outcome"] = HOSTILE_XSS_STRINGS[2]
    hostile_council["plain_english"] = HOSTILE_XSS_STRINGS[3]
    hostile_council["compliance_note"] = HOSTILE_XSS_STRINGS[4]
    hostile_council["providers"][0]["model"] = HOSTILE_XSS_STRINGS[0]
    hostile_council["providers"][0]["role"] = HOSTILE_XSS_STRINGS[1]
    hostile_council["providers"][0]["focus"] = HOSTILE_XSS_STRINGS[5]
    hostile_council["providers"][1]["channel"] = HOSTILE_XSS_STRINGS[2]

    hostile_go_live = json.loads(json.dumps(snap["go_live"]))
    hostile_go_live["owner_signoff_required"] = False
    hostile_go_live["owner_signoff_lock_label"] = HOSTILE_XSS_STRINGS[0]
    hostile_go_live["verdict"] = HOSTILE_XSS_STRINGS[1]
    hostile_go_live["score_formula"] = HOSTILE_XSS_STRINGS[5]
    hostile_go_live["readiness_score_pct"] = 100.0
    hostile_go_live["gates"][0]["title"] = HOSTILE_XSS_STRINGS[0]
    hostile_go_live["gates"][0]["plain_english"] = HOSTILE_XSS_STRINGS[1]
    hostile_go_live["gates"][0]["remediation"] = HOSTILE_XSS_STRINGS[2]
    hostile_go_live["gates"][-1]["status"] = "PASS"  # Attempt to bypass owner_signoff_gate

    res = _run_node(
        VM_HTML_HARNESS,
        tmp_path,
        payload={
            "clean": snap,
            "hostile_council": hostile_council,
            "hostile_go_live": hostile_go_live,
        },
    )

    # Clean AI Council checks
    clean_council_p = _assert_html_is_xss_safe(res["cleanCouncilHtml"])
    clean_council_txt = " ".join(clean_council_p.text_parts)
    assert "Gemini 4 Neon" in clean_council_txt
    assert "Codex GPT-6.2 Sol" in clean_council_txt
    assert "Claude" in clean_council_txt
    assert "Blind Round 1" in clean_council_txt
    assert "Round 2 Critique" in clean_council_txt
    assert "VETO SHIELD ARMED" in clean_council_txt
    assert "12/12" in clean_council_txt and "6/6" in clean_council_txt
    assert "Advisory-Only · Zero Order Authority" in clean_council_txt

    # Clean Go-Live Mission Control checks
    clean_gl_p = _assert_html_is_xss_safe(res["cleanGoLiveHtml"])
    clean_gl_txt = " ".join(clean_gl_p.text_parts)
    assert "OWNER SIGN-OFF LOCK ACTIVE" in clean_gl_txt
    assert "GO-LIVE 10-GATE MISSION CONTROL" in clean_gl_txt
    gate_tile_count = sum(1 for t, k, v in clean_gl_p.attrs if t == "article" and k == "data-war-room" and v == "gate-tile")
    assert gate_tile_count == 10
    assert "svg" in clean_gl_p.tags  # Circular readiness ring rendered inline

    # Hostile AI Council XSS escaping + immutable advisory-only lock
    hostile_council_p = _assert_html_is_xss_safe(res["hostileCouncilHtml"])
    hostile_council_txt = " ".join(hostile_council_p.text_parts)
    assert "Advisory-Only · Zero Order Authority" in hostile_council_txt
    assert "<script>" not in res["hostileCouncilHtml"]
    assert "&lt;script&gt;" in res["hostileCouncilHtml"]
    assert 'data-advisory-lock="true"' in res["hostileCouncilHtml"]

    # Hostile Go-Live XSS escaping + immutable Owner Sign-Off Lock & 95% cap
    hostile_gl_p = _assert_html_is_xss_safe(res["hostileGoLiveHtml"])
    hostile_gl_txt = " ".join(hostile_gl_p.text_parts)
    assert "OWNER SIGN-OFF LOCK ACTIVE" in hostile_gl_txt
    assert "95.0%" in hostile_gl_txt
    assert "100.0%" not in hostile_gl_txt
    assert "<script>" not in res["hostileGoLiveHtml"]
    assert "&lt;script&gt;" in res["hostileGoLiveHtml"]
    assert 'data-owner-signoff-lock="true"' in res["hostileGoLiveHtml"]
    assert 'data-gate-id="owner_signoff_gate" data-gate-status="WARN"' in res["hostileGoLiveHtml"]
