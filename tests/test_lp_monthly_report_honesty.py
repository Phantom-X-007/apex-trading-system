"""The monthly LP statement and fund-admin CSV never invent a number or relabel a study as a forward or verified result."""
from __future__ import annotations

import re

import pytest

from apex.app import apex2_data as A2
from apex.app import lp_monthly_report as LP


# ------------------------------------------------------------------------------------------------ monthly LP statement
def _gm(**over):
    gm = {"provenance_tier": "PAPER_SHADOW_ONLY", "mainnet_armed": False, "forward_tick": {}, "verified_study": {},
          "forward_paper_book": {"available": False}, "independent_multi_stack": {}, "execution_roi_monitor": {},
          "multi_venue_router": {}}
    gm.update(over)
    return gm


@pytest.fixture
def lp_cockpit(monkeypatch):
    box = {"gm": _gm()}
    monkeypatch.setattr(A2, "_load_grand_main_live_cockpit", lambda *a, **k: box["gm"])
    return box


def test_lp_statement_with_no_data_invents_nothing(tmp_path, lp_cockpit):
    html = LP.render_monthly_lp_html(tmp_path)
    assert "58.1" not in html                                  # the netting KPI used to default to -58.1 %
    assert "$0.00 residual" not in html and "7/7 crises" not in html
    assert "Verified" not in html
    assert "Forward paper book not available" in html
    kpis = re.findall(r'<div class="val[^"]*">([^<]*)</div>', html)
    assert kpis and all(v == "—" or v.startswith("— /") for v in kpis), kpis


def test_lp_statement_netting_none_is_a_dash_not_a_500(tmp_path, lp_cockpit):
    lp_cockpit["gm"] = _gm(independent_multi_stack={"same_account_netting": {"netting_compression_pct": None}})
    html = LP.render_monthly_lp_html(tmp_path)                 # raised TypeError (HTTP 500) before
    assert '<div class="val up">—</div>' in html
    lp_cockpit["gm"] = _gm(independent_multi_stack={"same_account_netting": {"netting_compression_pct": 61.25}})
    assert '<div class="val up">-61.2%</div>' in LP.render_monthly_lp_html(tmp_path)


def test_lp_forward_nav_never_falls_back_to_the_study(tmp_path, lp_cockpit):
    lp_cockpit["gm"] = _gm(verified_study={"ending_nav_usd": "287654.00", "cagr_pct": 37.1, "days": 400},
                           forward_tick={"all_exchanges_nav_usd": "287654.00", "ledger_head_sha16": "abcdef0123456789"})
    html = LP.render_monthly_lp_html(tmp_path)
    assert "$287,654.00" not in html                           # the study's NAV is never shown as the forward paper NAV
    assert "Simulated Study CAGR (Paper)" in html and "+37.10%" in html
    lp_cockpit["gm"]["forward_paper_book"] = {"available": True, "nav_usd": "201234.50", "latest_bar_date": "2026-11-24", "exact_conservation": True}
    html = LP.render_monthly_lp_html(tmp_path)
    assert "$201,234.50" in html and "$0.00 residual (exact conservation)" in html


def test_lp_csv_provenance_and_hash_describe_the_source_actually_used(tmp_path, lp_cockpit):
    rows = {r["item"]: r for r in LP.build_monthly_lp_csv_rows(tmp_path)}
    study, fwd = rows["Simulated Study Ending NAV (paper, real-PC data)"], rows["Forward Paper Book NAV"]
    assert study["value"] == study["provenance"] == study["audit_hash"] == ""
    assert fwd["value"] == fwd["provenance"] == fwd["audit_hash"] == ""
    assert all(r["provenance"] == "" for r in rows.values() if r["value"] == "")
    assert not any(r["value"] == "0.00" for r in rows.values())

    lp_cockpit["gm"] = _gm(verified_study={"ending_nav_usd": "287654.00"},
                           forward_tick={"all_exchanges_nav_usd": "287654.00", "ledger_head_sha16": "abcdef0123456789"})
    rows = {r["item"]: r for r in LP.build_monthly_lp_csv_rows(tmp_path)}
    study, fwd = rows["Simulated Study Ending NAV (paper, real-PC data)"], rows["Forward Paper Book NAV"]
    assert (study["value"], study["provenance"], study["audit_hash"]) == ("287654.00", "SIMULATED_STUDY_PAPER_NO_MID_FILLS", "")
    assert fwd["value"] == "" and fwd["audit_hash"] == ""     # no forward book: the forward ledger hash is not attached

    lp_cockpit["gm"]["forward_paper_book"] = {"available": True, "nav_usd": "201234.50"}
    fwd = {r["item"]: r for r in LP.build_monthly_lp_csv_rows(tmp_path)}["Forward Paper Book NAV"]
    assert (fwd["value"], fwd["provenance"], fwd["audit_hash"]) == ("201234.50", "LIVE_FORWARD_ON_DISK_PAPER", "abcdef0123456789")
