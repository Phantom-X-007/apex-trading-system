"""APEX Frontier v19.0.0 backend telemetry-truth tests (Build Agent A).

Covers: grand main cockpit real on-disk pass-through (equity curve, pillars, accounting waterfall, cost ladder,
capacity, DSR/PBO, 7-crisis stress, sleeves catalog) and key-mismatch fixes; an honest Cockpit Brief that never
contradicts the Hero and flags clamped carry / unverified Sharpe; evidence-based tear-sheet compliance lines;
predictions feed freshness (STALE > 48 h excluded from the active count) and no fabricated paper equity; audience
panel modes with viewer RBAC; and the stack_core / stack_combo guide copy. All fixtures are tmp_path-only, offline.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from apex.app import apex2_data as A2
from apex.app import cockpit_data as CD
from apex.app import guide as GD
from apex.app import predictions_data as PD
from apex.app import terminal_layouts as TL


def _strict(obj) -> str:
    return json.dumps(obj, allow_nan=False)


def _write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj), encoding="utf-8")


def _summary_fixture(n_curve: int = 200) -> dict:
    curve = [{"date": f"2026-{(i // 28) % 12 + 1:02d}-{i % 28 + 1:02d}", "nav_usd": f"{100000 + i * 10}.00"} for i in range(n_curve)]
    # Sort by date string so the fixture is monotonic, then inject malformed points that must be dropped.
    curve.sort(key=lambda r: r["date"])
    curve.insert(5, {"date": "2026-01-03", "nav_usd": "NaN"})
    curve.insert(6, {"date": "bad-date", "nav_usd": "100.00"})
    curve.insert(7, {"date": "2026-01-04", "nav_usd": "-5.00"})
    curve.insert(8, {"date": "2025-01-01", "nav_usd": "100.00"})  # non-monotonic -> dropped
    sleeves = {
        f"sleeve_{i:03d}": {
            "sleeve_id": f"sleeve_{i:03d}",
            "pillar": "TOP150_CRYPTO_DISAGGREGATED",
            "pruning_status": "ACTIVE_DIAMOND" if i % 2 else "CAUSALLY_QUARANTINED_BLEEDER",
            "latest_scaled_weight": round(0.001 * (i % 17), 4),
            "standalone_sharpe": 1.1,
            "pnl_contribution_usd": f"{i * 3}.50",
        }
        for i in range(130)
    }
    return {
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "engine_version": "20.0.0",
        "real_historical_market_data": True,
        "total_sleeves_loaded": 130,
        "date_range": {"start": "2024-01-01", "end": "2026-11-23", "sim_days": 1058},
        "flagship_grand_stack": {
            "metrics": {"cagr": 0.3059, "sharpe": 1.80, "max_drawdown": 0.1285, "dsr_320": 0.93512},
            "portfolio_telemetry": {"avg_enb": 5.62, "avg_gross_leverage": 3.1, "latest_regime": "TREND_EXPANSION"},
            "decimal_nav_accounting": {
                "rounding_mode": "ROUND_HALF_UP",
                "starting_nav_usd": "100000.00",
                "alpha_pnl_usd": "290000.00",
                "idle_yield_pnl_usd": "30000.00",
                "put_payoff_usd": "1000.00",
                "put_spend_usd": "2000.00",
                "rebal_cost_usd": "3000.00",
                "financing_cost_usd": "1000.00",
                "transfer_cost_usd": "428.44",
                "insolvency_writeoff_usd": "0.00",
                "net_pnl_usd": "314571.56",
                "ending_nav_usd": "414571.56",
                "conservation_residual_usd": "0.00",
                "exact_conservation_passed": True,
            },
            "pillars": {
                "TOP150_CRYPTO_DISAGGREGATED": {"pillar": "TOP150_CRYPTO_DISAGGREGATED", "avg_weight": 0.41, "pnl_contribution_usd": "150000.00", "sleeve_count": 9},
                "LIVE_EARLY_NOV_CORE": {"pillar": "LIVE_EARLY_NOV_CORE", "avg_weight": 0.22, "pnl_contribution_usd": "90000.00", "sleeve_count": 4},
                "BAD": "not-a-dict",
            },
            "sleeves": sleeves,
            "equity_curve_tail": curve,
        },
        "sleeve_hygiene_summary": {
            "total_sleeves": 130, "active_diamonds": 21, "active_diversifiers": 12,
            "causally_quarantined_bleeders": 36, "inactive_insufficient_data": 4, "causally_standby_marginal": 7,
        },
        "aum_capacity_by_venue_mode": {
            "ALL_EXCHANGES_SEPARATE_MARGIN": {
                "breakeven_aum_sr1_usd": 48_000_000.0,
                "optimal_profit_aum_usd": 120_000_000.0,
                "zero_alpha_aum_usd": 270_000_000.0,
                "tiers": [
                    {"aum_usd": 200000.0, "pov_pct": 0.01, "annual_impact_pct": 0.2, "net_ann_return_pct": 30.1, "net_sharpe": 1.78, "est_annual_profit_usd": 60200.0},
                    {"aum_usd": "bad"},
                ],
            },
            "HYPERLIQUID_ONLY": {"breakeven_aum_sr1_usd": 1.0},
        },
        "cost_stress_ladder": [
            {"cost_mult": 2.0, "cagr_pct": 21.5, "sharpe": 1.3, "max_drawdown_pct": 14.0, "ending_nav_usd": "300000.00", "passes_positive_return": True},
            {"cost_mult": 1.0, "cagr_pct": 30.59, "sharpe": 1.8, "max_drawdown_pct": 12.85, "ending_nav_usd": "414571.56", "passes_positive_return": True},
            {"cost_mult": "x"},
        ],
        "seven_crisis_stress": {
            "crises_covered": 7, "all_seven_covered": True, "insolvencies_ge_50pct": 0, "worst_crisis_loss_pct": 18.4,
            "crises": [
                {"crisis_id": "black_thursday_2020", "label": "2020-03 COVID Black Thursday", "window": "2020-03-08..2020-03-16",
                 "evaluation_mode": "EMPIRICAL_BETA_STRESS_MODEL", "est_loss_pct": 18.4, "insolvency_breach": False},
                {"label": "missing id -> dropped"},
            ],
        },
        "statistical_validation": {
            "purged_walk_forward_oos": {"oos_cagr_pct": 39.96, "oos_sharpe": 2.46},
            "cscv_pbo": {"pbo": 0.21875},
            "lookahead_invariance": {"passed": True},
        },
    }


def _gm_dir(root: Path) -> Path:
    d = root / "state" / "paper" / "grand_main_stack"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- 1. grand main real pass-through
def test_grand_main_real_pass_through_and_key_fixes(tmp_path):
    _write(_gm_dir(tmp_path) / "grand_main_summary.json", _summary_fixture())
    gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner")
    _strict(gm)

    vs = gm["verified_study"]
    assert vs["days"] == 1058  # sim_days key (generator schema) now read
    assert vs["oos_cagr_pct"] == 39.96  # already in % points: NOT re-scaled to 3996
    assert vs["dsr_320"] == 0.9351
    assert vs["cscv_pbo"] == 0.2188
    assert gm["sleeve_hygiene"]["causally_standby_marginal"] == 7

    curve = gm["equity_curve_tail"]
    assert 0 < len(curve) <= 180
    assert all(set(pt) == {"date", "nav_usd"} for pt in curve)
    dates = [pt["date"] for pt in curve]
    assert dates == sorted(dates) and len(set(dates)) == len(dates)
    assert all(not pt["nav_usd"].startswith("-") and pt["nav_usd"] != "NaN" for pt in curve)
    assert "bad-date" not in dates and "2025-01-01" not in dates

    pillars = {p["pillar_id"]: p for p in gm["pillars"]}
    assert set(pillars) == {"TOP150_CRYPTO_DISAGGREGATED", "LIVE_EARLY_NOV_CORE"}
    assert pillars["TOP150_CRYPTO_DISAGGREGATED"]["pnl_usd"] == "150000.00"
    assert pillars["TOP150_CRYPTO_DISAGGREGATED"]["weight_share"] == 0.41

    wf = gm["accounting_waterfall"]
    for k in ("starting_nav_usd", "alpha_pnl_usd", "idle_yield_pnl_usd", "put_payoff_usd", "put_spend_usd",
              "rebal_cost_usd", "financing_cost_usd", "transfer_cost_usd", "net_pnl_usd", "ending_nav_usd",
              "conservation_residual_usd"):
        assert isinstance(wf[k], str), k
    assert wf["ending_nav_usd"] == "414571.56"
    assert wf["exact_conservation_passed"] is True

    ladder = gm["cost_stress_ladder"]
    assert [r["multiplier"] for r in ladder] == [1.0, 2.0]
    assert ladder[1]["cagr_pct"] == 21.5 and ladder[1]["max_dd_pct"] == 14.0

    cap = gm["aum_capacity"]
    assert cap["breakeven_aum_sr1_usd"] == 48_000_000.0
    assert cap["optimal_profit_aum_usd"] == 120_000_000.0
    assert cap["zero_alpha_aum_usd"] == 270_000_000.0
    assert len(cap["tiers"]) == 1

    cr = gm["seven_crisis_stress"]
    assert cr["all_seven_covered"] is True and cr["insolvencies_ge_50pct"] == 0
    assert [c["crisis_id"] for c in cr["crises"]] == ["black_thursday_2020"]

    cat = gm["sleeves_catalog"]
    assert len(cat) == 100  # capped
    assert set(cat[0]) == {"sleeve_id", "bucket", "status", "pnl_usd", "sharpe", "weight"}
    weights = [abs(r["weight"] or 0.0) for r in cat]
    assert weights == sorted(weights, reverse=True)


def test_grand_main_oos_fallback_and_honest_empty_state(tmp_path):
    empty = A2._load_grand_main_live_cockpit(tmp_path)
    assert empty["equity_curve_tail"] == [] and empty["pillars"] == [] and empty["sleeves_catalog"] == []
    assert empty["accounting_waterfall"] == {} and empty["aum_capacity"] == {} and empty["seven_crisis_stress"] == {}
    assert empty["cost_stress_ladder"] == []
    assert empty["verified_study"]["dsr_320"] is None and empty["verified_study"]["cscv_pbo"] is None
    _strict(empty)

    doc = _summary_fixture(10)
    doc["statistical_validation"]["purged_walk_forward_oos"] = {"oos_cagr": 0.3996}
    doc["date_range"] = {"start": "2024-01-01", "end": "2026-11-23", "days": 900}
    doc["flagship_grand_stack"]["equity_curve_tail"] = [{"date": "2026-01-01", "nav_usd": "1e999999"}, {"date": "2026-01-02", "nav_usd": 1e308}]
    _write(_gm_dir(tmp_path) / "grand_main_summary.json", doc)
    gm = A2._load_grand_main_live_cockpit(tmp_path)
    assert gm["verified_study"]["oos_cagr_pct"] == 39.96  # fraction fallback scaled once
    assert gm["verified_study"]["days"] == 900  # legacy "days" key still honoured
    assert gm["equity_curve_tail"] == []  # unbounded exponents rejected, never fabricated
    _strict(gm)


# --------------------------------------------------------------------------- 2. honest cockpit brief
def test_brief_matches_hero_gross_and_marks_unmeasured(tmp_path):
    gm = {"forward_active": True, "summary_present": True, "forward_tick": {"all_exchanges_gross": 3.64, "regime": "TREND_EXPANSION"}}
    snap = A2._cockpit_brief_snapshot(gm, {"max_dd": -0.031, "sharpe": 1.4, "days": 120}, carry_ann_pct=12.0, primary_book="hl_core")
    assert snap["book_status"] == "PAPER_SHADOW_FORWARD"
    assert snap["gross"] == 3.64 and snap["net"] is None and snap["margin_util_pct"] is None
    brief = CD.explain_portfolio_plain_english(snap)
    _strict(brief)
    assert brief["metrics"]["gross"] == 3.64  # never 0.00x under a 3.64x hero
    assert brief["metrics"]["margin_util_pct"] is None and brief["metrics"]["net"] is None
    assert "margin_util_pct" in brief["metrics"]["unmeasured"]
    text = " ".join(brief["bullets"])
    assert "3.64x" in text and "0.00x" not in text
    assert "not measured" in text and "TREND_EXPANSION" in text

    empty = CD.explain_portfolio_plain_english(A2._cockpit_brief_snapshot({}, {}, carry_ann_pct=None))
    _strict(empty)
    assert empty["book_status"] == "UNMEASURED"
    assert empty["health_grade"] == "N/A" and empty["health_score"] is None
    assert empty["metrics"]["gross"] is None and empty["metrics"]["max_dd_pct"] is None
    assert "0.00x" not in " ".join(empty["bullets"])


def test_brief_flags_clamped_carry_and_unverified_sharpe():
    flagged = CD.explain_portfolio_plain_english({
        "gross": 1.2, "net": 0.02, "margin_util": 0.2, "carry_ann_pct": 5000.0,
        "max_dd_pct": 2.0, "sharpe": 11.05, "sharpe_window_days": 12, "halt_state": "OK", "crash_exit_pct": 0.0,
    })
    _strict(flagged)
    m = flagged["metrics"]
    assert m["carry_clamped"] is True and m["carry_ann_pct"] == 500.0 and m["carry_raw_ann_pct"] == 5000.0
    assert m["sharpe_unverified"] is True
    assert flagged["health_grade"] not in ("A+", "A") and flagged["health_score"] <= CD.FLAGGED_SCORE_CAP
    assert "CARRY_CLAMPED_AT_DISPLAY_CEILING" in flagged["data_quality_flags"]
    assert "SHARPE_UNVERIFIED_HIGH_SHARPE_IS_A_BUG" in flagged["data_quality_flags"]
    assert "SHARPE_SHORT_WINDOW" in flagged["data_quality_flags"]
    text = " ".join(flagged["bullets"])
    assert "UNVERIFIED" in text and "clamped" in text and "not a sustainable yield" in text
    assert "Hold steady" not in flagged["next_action"]

    outlier = CD.explain_portfolio_plain_english({"gross": 1.0, "net": 0.0, "margin_util": 0.1, "carry_ann_pct": 240.0, "max_dd_pct": 1.0, "sharpe": 2.0})
    assert outlier["metrics"]["carry_outlier"] is True and outlier["metrics"]["carry_clamped"] is False
    assert outlier["health_score"] <= CD.FLAGGED_SCORE_CAP

    healthy = CD.explain_portfolio_plain_english({"gross": 1.35, "net": 0.04, "margin_util": 0.22, "carry_ann_pct": 16.4, "max_dd_pct": 3.1, "sharpe": 2.25, "halt_state": "ACTIVE"})
    assert healthy["health_grade"] == "A+" and healthy["data_quality_flags"] == []


# --------------------------------------------------------------------------- 3. tear-sheet compliance evidence
def test_tearsheet_compliance_lines_require_on_disk_receipts(tmp_path):
    ts = A2.investor_tearsheet(root=tmp_path)
    _strict(ts)
    assert ts["anchors"].startswith("Policy target") and "receipt pending" in ts["anchors"]
    assert ts["anchors_evidence"] == "POLICY_TARGET_RECEIPT_PENDING"
    assert ts["custody"].startswith("Policy target") and ts["custody_evidence"] == "POLICY_TARGET_RECEIPT_PENDING"

    anc = tmp_path / "state" / "ledger" / "anchors"
    anc.mkdir(parents=True)
    (anc / "000003.digicert.tsr").write_bytes(b"\x30\x82token")
    (anc / "000003.sectigo.tsr").write_bytes(b"\x30\x82token")
    (anc / "000004.alice.ots").write_bytes(b"\x00ots")
    (anc / "000005.bob.ots").write_bytes(b"")  # empty file is not a receipt
    (anc / "notes.txt").write_text("ignored", encoding="utf-8")
    ts2 = A2.investor_tearsheet(root=tmp_path)
    assert ts2["anchors_evidence"] == "ON_DISK_RECEIPTS"
    assert ts2["anchor_receipts"] == {"rfc3161_tsr": 2, "opentimestamps_ots": 1}
    assert ts2["anchor_last_seq"] == 4
    assert ts2["anchors"].startswith("On-disk receipts") and "DigiCert + Sectigo" in ts2["anchors"]
    assert ts2["custody"].startswith("Policy target")  # no on-disk receipt exists for exchange withdrawal settings


# --------------------------------------------------------------------------- 4. predictions honesty
def test_predictions_stale_feed_excluded_from_active_count(tmp_path):
    state = tmp_path / "state"
    # Fresh (2h old) desk feed vs a 20-day-old fwd_desk feed vs a timestamp-less xyz journal row.
    _write(state / "desk" / "health.json", {"ok": True, "updated_at": "2026-11-24T08:00:00Z"})
    (state / "desk" / "decisions.jsonl").write_text(
        json.dumps({"ts": "2026-11-24T08:00:00Z", "event": "cycle", "level": 0, "risk": {"approved": True}}) + "\n", encoding="utf-8"
    )
    _write(state / "fwd_desk" / "summary.json", {"scored": "2026-11-04 05:00:00+00:00", "days": 3, "cells": [{"source": "wallet", "t_net": 1.0, "days": 3}]})
    (state / "xyz_orb").mkdir(parents=True)
    (state / "xyz_orb" / "journal.jsonl").write_text(json.dumps({"status": "scored", "long_trades": 1}) + "\n", encoding="utf-8")

    payload = PD.build_predictions_and_performance_payload(root=tmp_path, as_of_utc="2026-11-24T10:00:00Z")
    _strict(payload)
    eng = {e["id"]: e for e in payload["live_forward_engines"]}
    assert eng["desk_decisions"]["freshness"] == "FRESH" and eng["desk_decisions"]["fresh"] is True
    assert eng["fwd_desk"]["status"] == "STALE" and eng["fwd_desk"]["status_raw"] == "ACTIVE"
    assert eng["fwd_desk"]["feed_age_h"] == pytest.approx(485.0)
    assert eng["fwd_desk"]["summary_line"].startswith("STALE")
    assert eng["xyz_orb"]["freshness"] == "UNKNOWN_TIMESTAMP" and eng["xyz_orb"]["fresh"] is False
    assert eng["llm_desk"]["freshness"] == "NOT_WRITTEN"
    s = payload["summary"]
    assert s["live_on_disk_feeds_present"] == 3
    assert s["live_on_disk_feeds_active"] == 1  # never "3/9 active" when two feeds are stale/undated
    assert s["live_on_disk_feeds_stale"] == 1 and s["live_on_disk_feeds_unknown_timestamp"] == 1
    for pr in payload["alpha_predictions"]:
        assert isinstance(pr["feed_stale"], bool)

    # Future timestamps beyond 5 s of skew fail closed.
    future = PD._apply_feed_freshness({"present": True, "as_of_utc": "2026-11-25T00:00:00Z", "status": "ACTIVE"}, PD._parse_feed_ts("2026-11-24T00:00:00Z"))
    assert future["freshness"] == "FUTURE_TIMESTAMP_CLOCK_SKEW" and future["fresh"] is False


def test_paper_runner_snapshot_never_fabricates_equity():
    probe = {"tick_count": 0, "equity": {"equity_usd": 250_000.0, "initial_equity_usd": 250_000.0}, "regime": {}, "exposure": {"gross": 0.0}}
    for on_disk in (False, True):
        snap = PD._format_paper_runner_snap(probe, state_on_disk=on_disk)
        _strict(snap)
        assert snap["equity_usd"] is None and snap["initial_equity_usd"] is None
        assert snap["net_pnl_usd"] is None and snap["gross_exposure"] is None
        assert snap["observed"] is False and snap["empty_state_reason"]
        assert snap["market_regime"] is None and snap["live_order_capable"] is False
    assert PD._format_paper_runner_snap({}, state_on_disk=False)["status"] == "READY_STANDBY_PAPER_SHADOW"

    ticked = PD._format_paper_runner_snap(
        {"tick_count": 3, "last_tick_ts_utc": "2026-11-24T09:00:00Z", "equity": {"equity_usd": 251_234.5, "initial_equity_usd": 250_000.0},
         "regime": {"market_regime": "CALM_CARRY"}, "journal_integrity": {"valid": True, "entries": 3}},
        state_on_disk=True,
    )
    assert ticked["status"] == "ACTIVE_PAPER_STATE" and ticked["equity_usd"] == 251_234.5 and ticked["journal_valid"] is True


# --------------------------------------------------------------------------- 5. panel modes + RBAC
def test_panel_modes_owner_and_viewer_rbac():
    owner = TL.build_terminal_ux_payload(role="owner")
    assert [m["id"] for m in owner["panel_modes"]] == ["founder", "investor", "operator"]
    assert owner["default_mode"] == "founder"
    assert owner["default_workspace"] == TL.DEFAULT_WORKSPACE
    assert [w["id"] for w in owner["workspaces"]] == list(TL.WORKSPACE_PRESET_IDS)

    for role in ("viewer", "lp", "investor", "read_only", ""):
        v = TL.build_terminal_ux_payload(role=role)
        assert [m["id"] for m in v["panel_modes"]] == ["investor"], role
        assert v["default_mode"] == "investor" and v["read_only"] is True
        assert all(m["read_only"] is True for m in v["panel_modes"])
        assert v["default_workspace"] == "family_office_lp"

    owner["panel_modes"][0]["label"] = "MUTATED"
    assert TL.PANEL_MODES["founder"]["label"] == "Founder"  # deep copies
    for mid in TL.PANEL_MODE_IDS:
        assert TL.PANEL_MODES[mid]["default_workspace"] in TL.WORKSPACE_PRESET_IDS
    _strict(owner)


# --------------------------------------------------------------------------- 6. guide copy
def test_guide_names_stack_core_live_and_stack_combo_challenger():
    overview = {row[0]: row[1] for row in GD.OVERVIEW}
    live = overview["The live stack"]
    assert live.startswith("stack_core") and "challenger" in live and "stack_combo" in live
    assert "challenger" in GD.S["stack_combo"]["plain"]
    assert "what real money will run" not in GD.S["stack_combo"]["plain"]
    assert GD.ROLE.get("stack_core") == "live"
    assert GD.V2_ORDER == ("home", "terminal", "trade", "markets", "strategies", "risk", "treasury", "system", "admin")
