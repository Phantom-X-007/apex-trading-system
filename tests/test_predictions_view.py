"""Offline verification suite for Live Predictions, Forward Performance & Multi-Stack Telemetry.

Covers:
  1. Strict Python stdlib-only AST purity of ``apex/app/predictions_data.py``.
  2. Empty-directory resilience (zero fabricated live engine metrics; all 9 engines NOT YET WRITTEN).
  3. Rich mock ``state/`` parsing across all 9 live PC forward engines + ``state/shocks``.
  4. Real repo-root Wave 10-12 integration (Prime v3 + benchmarks, normalized equity curves <= 80 pts,
     12x12 correlation matrix, paper runner snapshot, vol surface skew/tail hedge, alpha & risk regimes)
     plus memoized repeat-call latency (< 0.5s) and monkeypatch-safe ``_BRIDGE_CACHE`` invalidation.
  5. Secret-path denylist refusal & recursive secret + raw-0x-address scrubbing.
  6. Strict RFC-8259 JSON serialization (``allow_nan=False``) even with NaN/Inf inputs.
  7. ``node --check`` + CSP ``'self'`` static security audit on ``predictions_viz.js``.
  8. Node VM interactive mount tests (``data-pr-filter``, ``data-pr-stack``, ``data-pr-search``,
     ``data-pr-engine-toggle``, ``WeakMap`` listener cleanup, inline ``<svg`` chart rendering)
     and hostile XSS escaping verification.
"""
from __future__ import annotations

import ast
import json
import math
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from apex import security_audit as SA
from apex.app import predictions_data as PD

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_PY = REPO_ROOT / "apex" / "app" / "predictions_data.py"
VIZ_JS = REPO_ROOT / "apex" / "app" / "static" / "v2" / "predictions_viz.js"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def _run_node_json(tmp_path: Path, name: str, script: str, payload: Any = None) -> Dict[str, Any]:
    node = _require_node()
    script_path = tmp_path / name
    script_path.write_text(script, encoding="utf-8")
    args = [node, str(script_path), str(VIZ_JS)]
    if payload is not None:
        p_file = tmp_path / (name + ".json")
        p_file.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(p_file))
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. AST Stdlib Purity
# ---------------------------------------------------------------------------
def test_predictions_data_ast_stdlib_only():
    tree = ast.parse(DATA_PY.read_text(encoding="utf-8"), filename=str(DATA_PY))
    stdlib = set(sys.stdlib_module_names)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, f"Relative import forbidden: level={node.level}"
            assert node.module, "Empty import module"
            imported.add(node.module.split(".")[0])
    non_stdlib = sorted(imported - stdlib)
    assert non_stdlib == [], f"predictions_data.py must import stdlib only, found: {non_stdlib}"


# ---------------------------------------------------------------------------
# 2. Empty-Directory Resilience (Zero Fabricated Live Engine Data)
# ---------------------------------------------------------------------------
def test_empty_dir_resilience_never_fabricates_live_state(tmp_path):
    payload = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T12:00:00Z")
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)

    assert decoded["read_only"] is True
    assert decoded["live_order_capable"] is False
    assert decoded["as_of_utc"] == "2026-11-22T12:00:00Z"

    summary = decoded["summary"]
    assert summary["live_on_disk_feeds_active"] == 0
    assert summary["live_on_disk_feeds_total"] == 9
    assert summary["live_order_capable"] is False
    assert summary["honest_posture"] == "LIVE FORWARD TELEMETRY + PAPER_SHADOW_ONLY MODELS"

    engines = decoded["live_forward_engines"]
    assert len(engines) == 9
    expected_ids = {
        "llm_desk",
        "fwd_desk",
        "whale_exit",
        "xyz_orb",
        "twin_exec",
        "outcome_taker",
        "desk_decisions",
        "kronos_fwd",
        "exec_microstructure",
    }
    assert {e["id"] for e in engines} == expected_ids
    for e in engines:
        assert e["present"] is False
        assert e["status"] == "NOT YET WRITTEN"
        assert e["metrics"] == {}
        assert e["recent_items"] == []
        assert e["live_order_capable"] is False

    # Zero LIVE_ON_DISK predictions should exist in an empty directory
    live_preds = [p for p in decoded["alpha_predictions"] if p["category"] == "LIVE_ON_DISK"]
    assert live_preds == []


# ---------------------------------------------------------------------------
# 3. Rich Mock state/ Parsing Across All 9 Live Forward Engines + Shocks
# ---------------------------------------------------------------------------
def test_rich_mock_state_parsing_across_all_on_disk_engines(tmp_path):
    state = tmp_path / "state"

    # 1. llm_desk
    (state / "llm_desk").mkdir(parents=True, exist_ok=True)
    (state / "llm_desk" / "enabled").write_text("2026-11-20 01:00:00", encoding="utf-8")
    _write_json(state / "llm_desk" / "summary.json", {
        "scored": "2026-11-22 04:05:00",
        "records": 24,
        "invalid": 1,
        "chain_ok": True,
        "cells_clearing": 1,
        "cells_total": 3,
        "cells": [{"coin": "BTC", "hold_d": 1, "scored": 12, "paired_bp": 18.4, "t": 2.15, "clears": False}],
    })
    _write_jsonl(state / "llm_desk" / "calls.jsonl", [
        {
            "symbol": "BTCUSDT",
            "coin": "BTC",
            "asof": "2026-11-21",
            "recorded_at": "2026-11-22T02:10:00Z",
            "status": "ok",
            "call": "long",
            "confidence": 0.78,
            "reason": "Funding reset and positive spot momentum across 7d.",
            "control": "short",
            "model": "abliteration-v1",
        },
        {
            "symbol": "SOLUSDT",
            "coin": "SOL",
            "asof": "2026-11-21",
            "recorded_at": "2026-11-22T02:11:00Z",
            "status": "ok",
            "call": "short",
            "confidence": 0.64,
            "reason": "Elevated perp funding with waning OI.",
            "control": "long",
            "model": "abliteration-v1",
        },
    ])

    # 2. fwd_desk
    _write_json(state / "fwd_desk" / "summary.json", {
        "scored": "2026-11-22 05:00:00+00:00",
        "days": 14,
        "look_days": None,
        "next_look": 28,
        "t_bar": 3.9,
        "cells": [
            {"source": "wallet", "universe": "crypto", "signal": "ranked_pos", "hold_h": 24, "days": 14, "side": 1, "net_bp_day": 11.4, "t_net": 1.92},
            {"source": "model", "universe": "crypto", "signal": "k24", "hold_h": 24, "days": 10, "side": 1, "net_bp_day": 6.2, "t_net": 1.10},
        ],
        "candidates": [],
    })

    # 3. whale_exit
    _write_json(state / "whale_exit" / "summary.json", {
        "whale_exit": {
            "cluster": 281,
            "weeks": 1,
            "events_scored": 4,
            "a_events": 4,
            "a_mean_bp": 42.5,
            "b_events": 2,
            "b_mean_bp": 15.1,
            "b_t": 1.44,
            "b_total": 0.003,
            "shadow_only": True,
            "verdict": "COLLECTING",
        }
    })
    _write_json(state / "whale_exit" / "scan.json", {"through": "2026-11-22 06:00:00"})
    _write_jsonl(state / "whale_exit" / "events.jsonl", [
        {"h": "2026-11-22 05:00:00", "coin": "ETH", "side": 1, "prev": 0.62, "cur": 0.21, "holders": 8, "universe": ["ETH", "BTC"]},
    ])

    # 4. xyz_orb
    _write_jsonl(state / "xyz_orb" / "journal.jsonl", [
        {"day": "2026-11-20", "status": "scored", "eligible": 22, "long_trades": 4, "long_bp": 34.5, "short_trades": 2, "short_bp": -11.0},
        {"day": "2026-11-21", "status": "scored", "eligible": 25, "long_trades": 3, "long_bp": 19.0, "short_trades": 3, "short_bp": 14.5},
    ])

    # 5. twin_exec
    _write_json(state / "twin_exec" / "status.json", {
        "ran": "2026-11-22T07:15:00",
        "rule": "twin_tight",
        "venue": "paper-twin",
        "paper": True,
        "connected": True,
        "halt": False,
        "equity": 10142.5,
        "day_pnl": 38.25,
        "stopped": False,
        "counts": {"entered": 7, "closed": 6, "failed_pairs": 0},
        "open": [{"pair": "xyz:NVDA|xyz:AMD", "side": "short a, long b", "since": 1763790000000, "gap_at_entry": 0.0036}],
    })
    _write_json(state / "twin_exec" / "book.json", {"rule": "twin_tight", "open": {"xyz:NVDA|xyz:AMD": {"sign": 1, "gap": 0.0036}}, "counts": {"entered": 7, "closed": 6}})
    _write_jsonl(state / "twin_exec" / "decisions.jsonl", [
        {"slot": 1763795700000, "now": 1763795701000, "pair": "xyz:NVDA|xyz:AMD", "held": True, "gap": 0.0031, "want": "hold", "action": "hold"},
    ])

    # 6. outcome_taker
    _write_jsonl(state / "outcome_taker" / "hours.jsonl", [
        {"hour": "2026-11-22T05:00:00", "active": 5, "signals": 2, "positions": 1, "no_book": 0, "closed": 0, "recorded_at": "2026-11-22T05:31:00"},
    ])
    _write_jsonl(state / "outcome_taker" / "positions.jsonl", [
        {"id": "101|2026-11-22T05:00:00", "hour": "2026-11-22T05:00:00", "outcome": 101, "name": "BTC > 100k Nov", "trades": 32, "net_usd": 1450.0, "side": "yes", "price": 0.62},
    ])
    _write_jsonl(state / "outcome_taker" / "settlements.jsonl", [
        {"outcome": 99, "payoff_yes": 1.0, "last_ts": "2026-11-21T23:00:00", "read_at": "2026-11-22T00:05:00"},
    ])

    # 7. desk_decisions
    _write_json(state / "desk" / "health.json", {"ok": True, "updated_at": "2026-11-22T07:00:00Z"})
    _write_json(state / "desk" / "state.json", {"peak": 12500.0, "day": "2026-11-22", "day_start": 12350.0, "last_cycle": "2026-11-22T07:00:00"})
    _write_jsonl(state / "desk" / "decisions.jsonl", [
        {
            "ts": "2026-11-22T07:00:02Z",
            "event": "cycle",
            "venue": "paper-hl",
            "cycle_id": "2026-11-22T07:00:00",
            "equity": 12420.0,
            "equity_after": 12420.0,
            "level": 0,
            "book_targets": {"HYPE": 0.14, "ARB": -0.09},
            "risk": {"approved": True, "reason": "ok"},
        },
    ])

    # 8. kronos_fwd
    (state / "kronos_fwd").mkdir(parents=True, exist_ok=True)
    (state / "kronos_fwd" / "enabled").write_text("2026-11-15 00:00:00", encoding="utf-8")
    p_batch = state / "kronos_fwd" / "preds" / "2026-11-22" / "04.parquet"
    p_batch.parent.mkdir(parents=True, exist_ok=True)
    p_batch.write_bytes(b"PAR1dummy")

    # 9. exec_microstructure (exec_meter + tape_lab)
    _write_json(state / "exec_meter" / "summary.json", {
        "ran": "2026-11-22 06:15:00+00:00",
        "runners": {
            "stack_core": {
                "orders": 180,
                "cycles": 34,
                "turnover_x_year": 42.5,
                "markout": {"900": {"bp": 1.35, "se": 0.8}},
            }
        },
    })
    _write_json(state / "tape_lab" / "summary.json", {
        "scored": "2026-11-22 06:00:00+00:00",
        "days": 11,
        "cells": [{"signal": "skill_flow", "universe": "crypto", "hold_h": 4, "days": 11, "t_net": 2.41}],
        "candidates": [],
    })

    # 10. shocks
    _write_jsonl(state / "shocks" / "2026-11-22.jsonl", [
        {
            "id": "shk001",
            "type": "funding_spike",
            "coin": "DOGE",
            "size": 4.8,
            "size_unit": "bp_per_hour",
            "detected_at": "2026-11-22T07:10:00Z",
            "detail": {"side": "longs_pay", "x_normal": 14.2},
            "linked": ["SHIB", "PEPE"],
        }
    ])

    payload = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T12:00:00Z")
    json.dumps(payload, allow_nan=False)

    assert payload["summary"]["live_on_disk_feeds_active"] == 9
    assert payload["summary"]["live_on_disk_feeds_total"] == 9

    eng_map = {e["id"]: e for e in payload["live_forward_engines"]}
    for eid in ("llm_desk", "fwd_desk", "whale_exit", "xyz_orb", "twin_exec", "outcome_taker", "desk_decisions", "kronos_fwd", "exec_microstructure"):
        assert eng_map[eid]["present"] is True, eid
        assert eng_map[eid]["status"] != "NOT YET WRITTEN", eid

    assert eng_map["llm_desk"]["metrics"]["records"] == 24
    assert eng_map["fwd_desk"]["metrics"]["cells_count"] == 2
    assert eng_map["whale_exit"]["metrics"]["events_total"] == 1
    assert eng_map["xyz_orb"]["metrics"]["scored_sessions"] == 2
    assert eng_map["twin_exec"]["metrics"]["open_pairs"] == 1
    assert eng_map["outcome_taker"]["metrics"]["positions_opened"] == 1
    assert eng_map["desk_decisions"]["metrics"]["decisions_logged"] == 1
    assert eng_map["kronos_fwd"]["metrics"]["forecast_batches"] == 1
    assert eng_map["exec_microstructure"]["metrics"]["exec_orders"] == 180

    live_preds = [p for p in payload["alpha_predictions"] if p["category"] == "LIVE_ON_DISK"]
    live_engines_seen = {p["engine"] for p in live_preds}
    assert {"LLM Multi-Agent Desk", "Whale Exit Flow", "Twin Pairs Exec", "Desk Decisions", "Shock Recorder"} <= live_engines_seen
    for pr in live_preds:
        assert pr["provenance"] == "LIVE FORWARD ON-DISK"
        assert pr["live_order_capable"] is False


# ---------------------------------------------------------------------------
# 4. Real Repo-Root Wave 10-12 Integration, Memoized Speed & Monkeypatch Keying
# ---------------------------------------------------------------------------
def test_repo_root_wave10_12_integration_and_memoized_latency(monkeypatch):
    PD.clear_bridge_cache()
    p1 = PD.build_predictions_and_performance_payload(root=REPO_ROOT)

    # Strict RFC-8259 JSON check
    encoded = json.dumps(p1, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded

    sp = p1["stack_performance"]
    assert sp["available"] is True
    assert sp["live_order_capable"] is False

    stacks = {s["stack_id"]: s for s in sp["stacks"]}
    assert "apex_prime_v3" in stacks
    assert "apex_all_weather_v2" in stacks
    assert len(stacks) >= 4

    for sid, s in stacks.items():
        curve = s["equity_curve"]
        assert 2 <= len(curve) <= 80, sid
        assert curve[0]["nav"] == pytest.approx(100.0)
        assert curve[0]["dd_pct"] == pytest.approx(0.0)
        assert s["provenance"] == "PAPER_SHADOW_ONLY"
        for pt in curve:
            assert math.isfinite(pt["nav"]) and pt["nav"] > 0.0
            assert math.isfinite(pt["dd_pct"]) and pt["dd_pct"] <= 0.0

    cm = sp["correlation_matrix"]
    assert cm["available"] is True
    assert len(cm["sleeve_ids"]) == 12
    assert len(cm["labels"]) == 12
    assert len(cm["matrix"]) == 12
    for i in range(12):
        assert len(cm["matrix"][i]) == 12
        assert cm["matrix"][i][i] == pytest.approx(1.0)
        for j in range(12):
            assert -1.0 <= cm["matrix"][i][j] <= 1.0
    assert cm["effective_bets_enb"] > 1.0

    pr_snap = sp["paper_runner_snapshot"]
    assert pr_snap["available"] is True
    assert pr_snap["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert pr_snap["live_order_capable"] is False
    assert pr_snap["live_orders_sent"] == 0

    cats_seen = {pr["category"] for pr in p1["alpha_predictions"]}
    assert {"PRIME_V3_TILTS", "OPTIONS_VOL", "RISK_REGIME", "ALPHA_SIGNALS"} <= cats_seen
    for pr in p1["alpha_predictions"]:
        assert 0.0 <= pr["conviction_pct"] <= 100.0
        assert pr["direction"] in PD.VALID_DIRECTIONS
        assert pr["provenance"] in PD.VALID_PROVENANCES
        assert pr["live_order_capable"] is False

    # Verify repeat call hits _BRIDGE_CACHE in < 0.5s (and returns independent deep copy!)
    p1["stack_performance"]["stacks"][0]["display_name"] = "MUTATED_BY_CALLER"
    t0 = time.perf_counter()
    p2 = PD.build_predictions_and_performance_payload(root=REPO_ROOT)
    elapsed_s = time.perf_counter() - t0
    assert elapsed_s < 0.5, f"Memoized repeat call too slow: {elapsed_s:.4f}s"
    assert p2["stack_performance"]["stacks"][0]["display_name"] != "MUTATED_BY_CALLER"

    # Verify _BRIDGE_CACHE keys follow (name, id(mod), id(fn)) and monkeypatching invalidates cleanly
    assert len(PD._BRIDGE_CACHE) >= 4
    for key in PD._BRIDGE_CACHE:
        assert isinstance(key, tuple) and len(key) == 3
        assert isinstance(key[0], str) and isinstance(key[1], int) and isinstance(key[2], int)

    import apex.alpha.lst_peg_yield_arb as lst_mod
    called = {"count": 0}
    orig_gen = lst_mod.generate_lst_peg_signals

    def _patched_gen(bars, *args, **kwargs):
        called["count"] += 1
        return orig_gen(bars, *args, **kwargs)

    monkeypatch.setattr(lst_mod, "generate_lst_peg_signals", _patched_gen)
    _ = PD.build_predictions_and_performance_payload(root=REPO_ROOT)
    assert called["count"] == 1


# ---------------------------------------------------------------------------
# 5. Secret-Path Refusal, Secret & Raw-0x-Address Scrubbing, RFC-8259 NaN Guard
# ---------------------------------------------------------------------------
def test_secret_refusal_0x_scrubbing_and_rfc8259_nan_guard(tmp_path):
    state = tmp_path / "state"
    # Plant forbidden secret files that MUST NEVER be read
    secret_sentinel = "SUPER_SECRET_SENTINEL_VALUE_999111"
    for rel in (
        "state/app/token",
        "state/app/token.txt",
        "state/app/viewers.json",
        "state/app/remote.json",
        "state/app/alerts.json",
        "state/run.ps1",
        ".env",
        "state/wallet.key",
    ):
        fp = tmp_path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(secret_sentinel, encoding="utf-8")
        assert PD.is_secret_path(fp, tmp_path) is True

    fake_addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    fake_priv = "0x" + ("de" * 32)
    fake_bearer = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload123456"
    fake_sk = "sk-live-secretTokenExample1234567890abcd"

    _write_jsonl(state / "llm_desk" / "calls.jsonl", [
        {
            "symbol": "BTCUSDT",
            "coin": "BTC",
            "asof": "2026-11-22",
            "recorded_at": "2026-11-22T02:00:00Z",
            "status": "ok",
            "call": "long",
            "confidence": float("nan"),  # non-finite input must sanitize safely
            "reason": f"Whale {fake_addr} key {fake_priv} {fake_bearer} {fake_sk}",
            "control": "short",
            "api_key": "SHOULD_BE_REDACTED_KEY",
        }
    ])
    _write_json(state / "exec_meter" / "summary.json", {
        "ran": "2026-11-22T05:00:00Z",
        "runners": {
            "stack_core": {
                "orders": 12,
                "cycles": 3,
                "turnover_x_year": float("inf"),
                "markout": {"900": {"bp": float("-inf"), "se": float("nan")}},
            }
        },
    })

    payload = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T12:00:00Z")
    blob = json.dumps(payload, allow_nan=False)

    assert secret_sentinel not in blob
    assert fake_addr not in blob
    assert fake_priv not in blob
    assert fake_sk not in blob
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in blob
    assert "SHOULD_BE_REDACTED_KEY" not in blob
    assert re.search(r"0x[0-9a-fA-F]{40,}", blob) is None
    assert "[REDACTED_ADDR]" in blob
    assert "[REDACTED_KEY]" in blob


# ---------------------------------------------------------------------------
# 6. JS Syntax (node --check), CSP 'self' & Static Security Audit
# ---------------------------------------------------------------------------
def test_predictions_viz_js_syntax_csp_and_security_audit():
    node = _require_node()
    proc = subprocess.run([node, "--check", str(VIZ_JS)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr

    js = VIZ_JS.read_text(encoding="utf-8")
    low = js.lower()

    urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", js)
    assert urls == [], f"External URLs forbidden in predictions_viz.js: {urls}"
    assert "http://" not in low and "https://" not in low

    for forbidden in (
        "fetch(",
        "xmlhttprequest",
        "websocket",
        "eventsource",
        "sendbeacon",
        "import(",
        "eval(",
        "new function",
        "function(",
        "document.write",
        "javascript:",
        "<script",
    ):
        assert forbidden not in low, f"Forbidden CSP/security token in predictions_viz.js: {forbidden}"

    inline_handlers = re.findall(
        r"\bon(?:click|input|change|submit|keydown|keyup|mousedown|mouseup|mouseover|mouseenter|mouseleave|focus|blur|load|error)\s*=",
        low,
    )
    assert inline_handlers == [], f"Inline DOM handlers forbidden: {inline_handlers}"

    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["findings"] == [], rep["findings"]


# ---------------------------------------------------------------------------
# 7. Node VM Interactive Mount, Inline SVG Charts, WeakMap Cleanup & Hostile XSS
# ---------------------------------------------------------------------------
NODE_VM_INTERACTIVE_SCRIPT = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const payload = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

// 1. CommonJS export check
const cjs = require(process.argv[2]);

// 2. Browser window + globalThis VM export check
const win = {};
const ctx = {
  window: win,
  console,
  Math,
  Number,
  Object,
  Array,
  String,
  Boolean,
  JSON,
  Date,
  Map,
  Set,
  WeakMap,
  RegExp,
  parseInt,
  parseFloat,
  isFinite,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx, { filename: "predictions_viz.js" });

const api = win.ApexPredictions;
if (!api || !ctx.globalThis.ApexPredictions || !cjs.mountPredictionsView) {
  throw new Error("Missing ApexPredictions exports");
}

function mkContainer() {
  const listeners = { click: [], input: [] };
  let adds = 0, removes = 0;
  return {
    innerHTML: "",
    addEventListener(type, fn) {
      adds += 1;
      (listeners[type] = listeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      removes += 1;
      listeners[type] = (listeners[type] || []).filter((f) => f !== fn);
    },
    dispatch(type, target) {
      for (const fn of (listeners[type] || []).slice()) {
        fn({ target });
      }
    },
    stats() { return { adds, removes, clickLen: listeners.click.length, inputLen: listeners.input.length }; },
  };
}

const el = mkContainer();
const ctrl1 = api.mountPredictionsView(el, payload);
const initialHtml = el.innerHTML;

// Interactive 1: filter chip click (data-pr-filter="OPTIONS_VOL")
el.dispatch("click", { getAttribute: (a) => (a === "data-pr-filter" ? "OPTIONS_VOL" : null) });
const afterFilterState = ctrl1.getState();
const afterFilterHtml = el.innerHTML;

// Interactive 2: toggle stack visibility (data-pr-stack="hl_core")
el.dispatch("click", { getAttribute: (a) => (a === "data-pr-stack" ? "hl_core" : null) });
const afterStackState = ctrl1.getState();
const afterStackHtml = el.innerHTML;

// Interactive 3: reset filter to ALL then search (data-pr-search="1")
el.dispatch("click", { getAttribute: (a) => (a === "data-pr-filter" ? "ALL" : null) });
el.dispatch("input", { value: "BTC", getAttribute: (a) => (a === "data-pr-search" ? "1" : null) });
const afterSearchState = ctrl1.getState();
const afterSearchHtml = el.innerHTML;

// Interactive 4: expand engine recent items (data-pr-engine-toggle="llm_desk")
el.dispatch("click", { getAttribute: (a) => (a === "data-pr-engine-toggle" ? "llm_desk" : null) });
const afterExpandState = ctrl1.getState();

// WeakMap lifecycle check: remount on SAME container must remove old listeners cleanly
const ctrl2 = api.mountPredictionsView(el, payload);
const statsAfterRemount = el.stats();
ctrl2.destroy();
const statsAfterDestroy = el.stats();

// Hostile XSS injection test
const hostile = JSON.parse(JSON.stringify(payload));
hostile.alpha_predictions.unshift({
  id: 'xss"><script>alert(1)</script>',
  engine: '<img src=x onerror=alert(2)>EvilEngine',
  category: 'LIVE_ON_DISK',
  asset: '<svg onload=alert(3)>BTC',
  direction: 'LONG',
  conviction_pct: 88,
  signal_score: 0.9,
  expected_edge: '" onmouseover="evil()',
  horizon: '1D<script>x()</script>',
  rationale: '<script>steal()</script><img src=x onerror=pwn()>',
  as_of_utc: '2026-11-22T00:00:00Z',
  provenance: 'LIVE FORWARD ON-DISK',
  live_order_capable: false,
});
hostile.live_forward_engines[0].label = '<script>bad()</script>LLM';
hostile.stack_performance.stacks[0].display_name = '<img src=x onerror=alert(9)>Prime';
const xssHtml = api.renderPredictionsView(hostile, { expandedEngines: { llm_desk: true } });

process.stdout.write(JSON.stringify({
  initialHtml,
  afterFilterState,
  afterFilterHtml,
  afterStackState,
  afterStackHtml,
  afterSearchState,
  afterSearchHtml,
  afterExpandState,
  statsAfterRemount,
  statsAfterDestroy,
  xssHtml,
}));
"""


def test_node_vm_interactive_mount_svg_charts_and_xss_escaping(tmp_path):
    payload = PD.build_predictions_and_performance_payload(root=REPO_ROOT)
    res = _run_node_json(tmp_path, "vm_pred.js", NODE_VM_INTERACTIVE_SCRIPT, payload)

    init_html = res["initialHtml"]
    assert 'data-pr-svg="equity"' in init_html
    assert 'data-pr-svg="drawdown"' in init_html
    assert 'data-pr-svg="corr"' in init_html
    assert init_html.count("<svg") >= 3
    assert "#d6fb3e" in init_html
    assert "LIVE FORWARD ON-DISK" in init_html
    assert "PAPER_SHADOW_ONLY" in init_html
    assert "OFFLINE CAUSAL FORECAST" in init_html
    assert 'data-pr-filter="OPTIONS_VOL"' in init_html
    assert 'data-pr-stack="apex_prime_v3"' in init_html
    assert 'data-pr-search="1"' in init_html

    # Filter click isolated OPTIONS_VOL predictions
    assert res["afterFilterState"]["categoryFilter"] == "OPTIONS_VOL"
    assert 'data-pr-category="OPTIONS_VOL"' in res["afterFilterHtml"]
    assert 'data-pr-category="PRIME_V3_TILTS"' not in res["afterFilterHtml"]

    # Stack toggle hid hl_core from SVG polyline series
    assert res["afterStackState"]["hiddenStacks"].get("hl_core") is True
    assert 'data-pr-series="hl_core"' not in res["afterStackHtml"]
    assert 'data-pr-series="apex_prime_v3"' in res["afterStackHtml"]

    # Search input updated state and filtered rendered board
    assert res["afterSearchState"]["search"] == "BTC"
    assert "BTC" in res["afterSearchHtml"]

    # Engine toggle updated expandedEngines
    assert res["afterExpandState"]["expandedEngines"].get("llm_desk") is True

    # WeakMap remount cleanup: exactly 1 click + 1 input listener active after remount, 0 after destroy
    assert res["statsAfterRemount"]["removes"] == 2
    assert res["statsAfterRemount"]["clickLen"] == 1
    assert res["statsAfterRemount"]["inputLen"] == 1
    assert res["statsAfterDestroy"]["clickLen"] == 0
    assert res["statsAfterDestroy"]["inputLen"] == 0

    # Strict XSS escaping: no raw injected tags and zero unescaped on*= attributes inside any HTML tag
    xss_html = res["xssHtml"]
    assert "<script" not in xss_html.lower()
    assert "<img " not in xss_html.lower()
    assert "<svg onload=" not in xss_html.lower()
    assert "&lt;script&gt;" in xss_html
    assert "&lt;img src=x onerror=alert(9)&gt;" in xss_html
    assert "&quot; onmouseover=&quot;evil()" in xss_html
    html_tags = re.findall(r"<[^>]+>", xss_html)
    assert len(html_tags) > 20
    for tag in html_tags:
        assert not re.search(r"\bon[a-z]+\s*=", tag, re.IGNORECASE), f"Unescaped inline handler in tag: {tag}"
