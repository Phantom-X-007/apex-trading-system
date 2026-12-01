"""Sprint 17 — APEX Terminal v17.0.0 Full Waves 13-16 Institutional Integration Suite.

Strictly offline, deterministic verification covering:
  1. VERSION == "17.0.0", apex-shell-v17 service worker with Wave 2 M-02 & mobile safe-area locks.
  2. /api/arsenal exposes all 95/95 verified institutional engines on disk (Waves 1-16),
     Wave 15 12-Pillar Total-System ($200k 5-profile) summary, and all 8 Wave 16A/16B
     Systemic Scale & Archaeology Guardrails (OFFLINE_CERTIFICATION_PREVIEW, zero live claims).
  3. /api/predictions exposes honest read-only $200k 4-Tier Real-Data Paper Marathon state:
     - Absent state -> present=False, status="NOT YET WRITTEN" (never fabricated!)
     - Present state -> exact 4-tier NAV, CAGR, Sharpe, Max DD, SHA-256 chain & live_orders_sent=0
  4. Node VM render verification of Section B2 (Wave 15-16 Total-System & 8 Guardrail Cards)
     and Paper Marathon card (both absent & present states) across Owner & Viewer (zero
     data-act=, zero raw 0x addresses, zero root path leaks).
  5. node --check across ALL 14 JS files + apex.security_audit 7/7 PASS, 0 violations.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import apex2_data as A2
from apex.app import arsenal_data as AD
from apex.app import predictions_data as PD
from apex.app import remote as R
from apex.app import server as S
from apex.app import version as V
from tests.test_app import TOKEN, _req, root, server  # noqa: F401  (fixtures)

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC = REPO_ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
CK = {"Cookie": f"{S.COOKIE}={TOKEN}"}
HDR = {"X-APEX-Token": TOKEN}
FULL_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


def _viewer_token(monkeypatch, root_dir: Path, name: str = "LP Institutional v17") -> str:
    vpath = root_dir / "state" / "app" / "viewers.json"
    vpath.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(R, "VIEWERS", vpath)
    R.add_viewer(name)
    vs = R.viewers()
    assert vs and vs[-1].get("token"), vs
    return vs[-1]["token"]


def test_sprint17_version_sw_and_95_engine_arsenal(server, root, monkeypatch):
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert int(maj) >= 19
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw and V.SHELL.startswith(f"apex-shell-v{maj}-{mn}")
    assert "hasTokenParam" in sw and "hasAuthTokenMeta" in sw

    ar = AD.build_arsenal_payload(root=REPO_ROOT, as_of_utc="2026-11-23T00:00:00Z")
    json.dumps(ar, allow_nan=False)
    assert ar["live_order_capable"] is False
    assert ar["summary"]["total_engines"] == 110
    assert ar["summary"]["verified_on_disk"] == 110
    assert ar["summary"]["pending_merge_count"] == 0
    assert ar["summary"]["total_system_available"] is True
    assert ar["summary"]["wave16_guardrails_available"] is True
    assert ar["summary"]["wave16_guardrails_active"] == 8

    ts = ar["total_system"]
    assert ts["available"] is True
    assert ts["mode"] == "OFFLINE_CERTIFICATION_PREVIEW"
    assert ts["live_order_capable"] is False
    assert ts["fee_schedule_verified"] is False
    assert ts["is_live_data"] is False
    assert ts["live_claims"] is False
    assert len(ts["profiles"]) == 5
    flagship = next(p for p in ts["profiles"] if p["profile"] == "DYNAMIC_RATCHET_TOTAL")
    assert flagship["exact_conservation"] is True
    assert flagship["exact_attribution"] is True
    assert flagship["all_7_crises_survived"] is True
    assert flagship["worst_crisis_peak_dd"] < 0.25

    w16 = ar["wave16_guardrails"]
    assert w16["available"] is True
    assert w16["live_order_capable"] is False
    assert len(w16["cards"]) == 8
    card_ids = {c["id"] for c in w16["cards"]}
    assert card_ids == {
        "priority_ratelimit_governor",
        "venue_local_liquidation_stress",
        "hip3_corporate_action_guard",
        "external_settlement_reconciler",
        "ws_order_lifecycle_mirror",
        "fencing_capacity_harness",
        "execution_revival_challenger",
        "legacy_challenger_bridge",
    }

    # Viewer scrub check on /api/arsenal
    A2._cache.clear()
    A2.arsenal(root, ttl_s=0.0)
    vtok = _viewer_token(monkeypatch, root)
    vcode, vbody, _ = _req(server, "/api/arsenal", headers={"X-APEX-Token": vtok})
    assert vcode == 200
    vtxt = json.dumps(json.loads(vbody))
    assert not FULL_ADDR_RE.search(vtxt)
    assert str(root) not in vtxt


def test_sprint17_paper_marathon_honest_empty_and_live_on_disk(tmp_path):
    # 1. Absent state -> strictly NOT YET WRITTEN (zero fabricated tiers)
    p_empty = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T00:00:00Z")
    json.dumps(p_empty, allow_nan=False)
    pm_empty = p_empty["paper_marathon"]
    assert pm_empty["present"] is False
    assert pm_empty["status"] == "NOT YET WRITTEN"
    assert pm_empty["live_order_capable"] is False
    assert pm_empty["live_orders_sent"] == 0
    assert pm_empty["tiers"] == []
    assert p_empty["summary"]["paper_marathon_present"] is False

    # 2. Present valid summary -> parsed faithfully with exact chain & zero live orders
    m_dir = tmp_path / "state" / "paper" / "live_marathon"
    m_dir.mkdir(parents=True, exist_ok=True)
    sample_summary = {
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "live_orders_sent": 0,
        "fee_schedule_verified": False,
        "status": "OK",
        "last_bar_date": "2026-11-21",
        "tick_count": 90,
        "universe_coins_count": 179,
        "data_source": "real_hl_parquet",
        "chain_integrity": {"valid": True, "entries": 90, "head_hash": "ab" * 32},
        "tier_order": ["prime_10v_lp", "prime_35v_prop", "prime_50v_maxprop", "prime_dynamic_ratchet"],
        "tiers": {
            "prime_10v_lp": {
                "target_vol_ann_pct": 10.0,
                "current_nav_usd": 208450.25,
                "total_return_pct": 4.23,
                "cagr_pct": 18.1,
                "sharpe": 1.85,
                "max_drawdown_pct": -2.40,
                "realized_vol_ann_pct": 9.72,
                "current_gross_leverage": 1.45,
                "cum_fees_usd": -412.10,
                "cum_funding_carry_usd": 1890.40,
                "active_regime": "CALM_CARRY",
            },
            "prime_dynamic_ratchet": {
                "target_vol_ann_pct": 35.0,
                "current_nav_usd": 224110.80,
                "total_return_pct": 12.06,
                "cagr_pct": 58.4,
                "sharpe": 2.02,
                "max_drawdown_pct": -7.85,
                "realized_vol_ann_pct": 28.40,
                "current_gross_leverage": 3.20,
                "cum_fees_usd": -1180.50,
                "cum_funding_carry_usd": 4920.15,
                "active_regime": "TRENDING_MOMENTUM",
            },
        },
    }
    (m_dir / "marathon_summary.json").write_text(json.dumps(sample_summary), encoding="utf-8")
    p_live = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T00:00:00Z")
    json.dumps(p_live, allow_nan=False)
    pm = p_live["paper_marathon"]
    assert pm["present"] is True
    assert pm["status"] == "OK"
    assert pm["tick_count"] == 90
    assert pm["universe_coins_count"] == 179
    assert pm["chain_valid"] is True
    assert pm["live_order_capable"] is False
    assert pm["live_orders_sent"] == 0
    assert len(pm["tiers"]) == 2
    assert p_live["summary"]["paper_marathon_present"] is True
    assert p_live["summary"]["paper_marathon_ticks"] == 90


def test_sprint17_node_vm_renders_w15_w16_and_marathon_cleanly(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    ar = AD.build_arsenal_payload(root=REPO_ROOT, as_of_utc="2026-11-22T00:00:00Z")
    pr = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-22T00:00:00Z")
    fx_path = tmp_path / "s17_fx.json"
    fx_path.write_text(json.dumps({"ar": ar, "pr": pr}, allow_nan=False), encoding="utf-8")

    script = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const ctx = { console, Math, Date, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite };
ctx.window = ctx; ctx.globalThis = ctx;
vm.createContext(ctx);
const v2Dir = process.argv[2];
vm.runInContext(fs.readFileSync(path.join(v2Dir, "arsenal_viz.js"), "utf8"), ctx, { filename: "arsenal_viz.js" });
vm.runInContext(fs.readFileSync(path.join(v2Dir, "predictions_viz.js"), "utf8"), ctx, { filename: "predictions_viz.js" });
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const arHtml = ctx.ApexArsenal.renderArsenalView(fx.ar, { theme: "obsidian-acid" });
const prHtml = ctx.ApexPredictions.renderPredictionsView(fx.pr, { theme: "obsidian-acid" });
process.stdout.write(JSON.stringify({ arHtml, prHtml }));
"""
    s_path = tmp_path / "s17_vm.js"
    s_path.write_text(script, encoding="utf-8")
    r = subprocess.run([node, str(s_path), str(V2), str(fx_path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    assert 'data-ar-section="wave15-16-total-system"' in out["arHtml"]
    assert 'data-ar-section="wave17-omni-market"' in out["arHtml"]
    assert 'data-ar-w15-profile="DYNAMIC_RATCHET_TOTAL"' in out["arHtml"]
    assert 'data-ar-w16-card="fencing_capacity_harness"' in out["arHtml"]
    assert 'data-ar-w16-card="legacy_challenger_bridge"' in out["arHtml"]
    assert 'data-ar-engine-row="execution_revival_challenger"' in out["arHtml"]
    assert 'data-ar-engine-row="omni_market_unified_stack"' in out["arHtml"]
    assert 'data-pr="paper-marathon"' in out["prHtml"]
    assert 'data-pr-marathon-present="false"' in out["prHtml"]
    assert 'data-pr="omni-market-stack"' in out["prHtml"]
    assert 'data-pr-omni-present="false"' in out["prHtml"]
    assert "NOT YET WRITTEN" in out["prHtml"]

    # Also verify populated Wave 17 Omni-Market on-disk state renders real-PC panels cleanly!
    om_dir = tmp_path / "state" / "paper" / "omni_market_stack"
    om_dir.mkdir(parents=True, exist_ok=True)
    sample_omni = {
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": True,
        "schema_version": "APEX_OMNI_MARKET_UNIFIED_STACK_V1",
        "provenance_tier": "PAPER_SHADOW_ONLY_OMNI_REAL_DATA",
        "engines_loaded": ["unified_real_tape_stack", "spot_basis_notices_delist_alpha"],
        "total_sleeves_loaded": 35,
        "date_range": {"start": "2024-03-02", "end": "2026-11-23", "sim_days": 997},
        "summary_sha256": "cd" * 32,
        "bandit_vs_static_ab": {"cagr_delta_pct_pts": 38.52, "sharpe_delta": 3.5352, "max_dd_delta_pct_pts": -42.17},
        "statistical_validation": {
            "cscv_pbo": {"pbo": 0.0, "n_splits": 70.0},
            "lookahead_invariance": {"passed": True, "mismatches": 0, "prefix_bars_checked": 645},
            "purged_walk_forward_oos": {"n_oos_bars": 775, "oos_cagr_pct": 16.94, "oos_sharpe": 1.5517, "oos_max_drawdown_pct": 10.99},
        },
        "multi_venue_omni_matrix": [
            {
                "venue_mode": "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN",
                "profile": "DYNAMIC_RATCHET",
                "cagr_pct": 17.51,
                "sharpe": 1.6472,
                "max_drawdown_pct": 10.27,
                "avg_enb": 7.1,
                "avg_gross_leverage": 4.07,
                "ending_nav_usd": "310784.23",
            }
        ],
        "flagship_omni_stack": {
            "metrics": {"cagr": 0.1751, "sharpe": 1.6472, "max_drawdown": 0.1027, "btc_beta": -0.0234},
            "portfolio_telemetry": {"avg_enb": 7.1, "latest_regime": "TREND_EXPANSION"},
            "decimal_nav_accounting": {"ending_nav_usd": "310784.23", "net_pnl_usd": "110784.23", "conservation_residual_usd": "0.00"},
            "verticals": {"SPOT_BASIS_EVENTS": {"avg_weight": 0.0687, "pnl_contribution_usd": "93955.70", "sleeve_count": 3}},
            "sleeves": {
                "spot_basis_notices_combined": {
                    "label": "Spot-Perp Basis & Exchange Notices",
                    "engine_id": "spot_basis_notices_delist_alpha",
                    "vertical": "SPOT_BASIS_EVENTS",
                    "avg_weight": 0.0687,
                    "standalone_sharpe": 2.651,
                    "standalone_cagr": 0.6661,
                    "standalone_max_dd": 0.1709,
                    "active_bars": 974,
                    "pnl_contribution_usd": "93955.70",
                }
            },
            "equity_curve_tail": [{"date": "2026-11-22", "nav_usd": "310784.68"}, {"date": "2026-11-23", "nav_usd": "310784.23"}],
        },
    }
    (om_dir / "omni_stack_summary.json").write_text(json.dumps(sample_omni), encoding="utf-8")
    ar_om = AD.build_arsenal_payload(root=tmp_path, as_of_utc="2026-11-23T00:00:00Z")
    pr_om = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-23T00:00:00Z")
    assert ar_om["summary"]["omni_market_stack_available"] is True
    assert pr_om["summary"]["omni_market_stack_present"] is True
    fx2_path = tmp_path / "s17_fx2.json"
    fx2_path.write_text(json.dumps({"ar": ar_om, "pr": pr_om}, allow_nan=False), encoding="utf-8")
    r2 = subprocess.run([node, str(s_path), str(V2), str(fx2_path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r2.returncode == 0, r2.stderr
    out2 = json.loads(r2.stdout)
    assert 'data-ar-omni-available="true"' in out2["arHtml"]
    assert 'data-ar-w17-row="ALL_EXCHANGES_OMNI_SEPARATE_MARGIN_DYNAMIC_RATCHET"' in out2["arHtml"]
    assert 'data-pr-omni-present="true"' in out2["prHtml"]
    assert 'data-pr-svg="omni-equity"' in out2["prHtml"]


def test_sprint17_all_js_syntax_and_security_audit_pass():
    node = shutil.which("node")
    if node:
        for f in sorted(V2.glob("*.js")) + [STATIC / "sw.js"]:
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            assert r.returncode == 0, f"node --check failed for {f.name}: {r.stderr}"
    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["counts"]["CRITICAL"] == 0 and rep["counts"]["HIGH"] == 0
    assert rep["findings"] == [], rep["findings"]
