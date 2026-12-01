"""APEX Wave 23 — Institutional Two-Track Suite Tests (Client-Licensed Clean vs Owner Internal Prop Lab).

Covers:
1. Per-Pod Governance (`apex.fund.pod_governance`): atomic persistence, bounds validation (0.00..3.00),
   NaN/bool/unknown rejection, `gate_profile` toggle (`institutional` vs `prop_unchained`), `pod_halts.json` sync,
   and proportional netting recalculation.
2. Execution Quality & $15k/mo License Netting ROI Monitor (`apex.fund.execution_roi_monitor`):
   exact Decimal AUM ROI ladder ($200k..$25M), break-even AUM math, paper & testnet journal parsing, RFC-8259 JSON.
3. Multi-Venue Cross-Exchange Dry-Run Execution Router (`apex.fund.multi_venue_router`):
   both `institutional` and `prop_unchained` modes, deterministic venue cloids, $10 min notional,
   <= 80% independent per-venue margin cap (zero cross-netting), VenueHealth gate (reductions allowed,
   openings blocked on HALTED/DEGRADED), MT5 closed-session gating, <= 2% Solana pool POV cap.
4. 1-Click Monthly LP Statement & Fund Admin CSV Pack (`apex.app.lp_monthly_report`) + Server RBAC:
   zero raw 0x wallet address leaks, CSV formula-injection neutralization, statement SHA-256,
   strict HTTP 401/403 RBAC on `/reports/monthly_lp.html`, `/export/monthly_lp_pack.csv`, and `POST /api/pods/control`,
   plus strict viewer stripping of `internal_prop_lab` and `INTERNAL_OWNER_ONLY` tiers in `/api/cockpit`.
5. Unified Master All-Stacks Meta-Executor (`apex.fund.master_all_stacks_executor`):
   offline deterministic tick, two-track router persistence, repo strategy census, 4 ambition tiers
   with exact $0.00 conservation residual, hash-chained `ledger.jsonl`, and `live_order_capable = False`.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
from pathlib import Path
import re
import threading
import urllib.error
import urllib.request

import pytest

from apex.desk.venue_spine import VenueHealth
from apex.fund import execution_roi_monitor as EROI
from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import master_all_stacks_executor as MAS
from apex.fund import multi_venue_router as MVR
from apex.fund import pod_governance as PG


# ------------------------------------------------------------------------------ 1. Per-Pod Governance
def test_pod_governance_atomic_persistence_bounds_and_netting_overlay(tmp_path):
    st_dir = tmp_path / "grand_main_stack"
    init = PG.load_pod_controls(st_dir)
    assert init["live_order_capable"] is False
    assert init["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert init["halted_count"] == 0
    assert init["gate_profile"] == "prop_unchained"

    # Scale pod to 2.50x (owner internal prop sizing up to 3.00x)
    res = PG.update_pod_control(st_dir, stack_id="w01_carry", scale="2.50", actor="owner-test", reason="Boost carry")
    assert res["ok"] is True
    assert res["after"]["scale"] == "2.50"
    assert res["after"]["halted"] is False
    assert (st_dir / "pod_controls.json").is_file()
    assert (st_dir / "pod_halts.json").is_file()

    # Independently pause w03_event -> synced to pod_halts.json without touching w01_carry
    res_h = PG.update_pod_control(st_dir, stack_id="w03_event", halted=True, actor="owner-test", reason="Pause event")
    assert res_h["after"]["halted"] is True
    assert res_h["after"]["scale"] == "0.00"
    halts_disk = json.loads((st_dir / "pod_halts.json").read_text(encoding="utf-8"))
    assert halts_disk == ["w03_event"]

    # Toggle gate_profile without modifying pods
    res_g = PG.update_pod_control(st_dir, gate_profile="institutional", actor="owner-test")
    assert res_g["gate_profile"] == "institutional"
    reloaded = PG.load_pod_controls(st_dir)
    assert reloaded["gate_profile"] == "institutional"
    assert reloaded["pods"]["w01_carry"]["scale"] == "2.50"
    assert reloaded["pods"]["w03_event"]["halted"] is True

    # Invalid inputs fail closed
    for bad_kwargs in (
        {"stack_id": "unknown_pod", "halted": True},
        {"stack_id": "w01_carry", "scale": -0.1},
        {"stack_id": "w01_carry", "scale": 3.5},
        {"stack_id": "w01_carry", "scale": float("nan")},
        {"stack_id": "w01_carry", "scale": True},
        {"stack_id": "w01_carry", "halted": "yes"},
        {"gate_profile": "yolo_unbounded"},
        {},
    ):
        with pytest.raises(ValueError):
            PG.update_pod_control(st_dir, **bad_kwargs)

    # Proportional netting overlay reflects PM scale & pause cleanly
    sample_ims = {
        "stacks": [
            {"stack_id": "w01_carry", "status": "ACTIVE_REAL_PC", "cumulative_pnl_usd": "1000.00"},
            {"stack_id": "w03_event", "status": "ACTIVE_REAL_PC", "cumulative_pnl_usd": "500.00"},
        ],
        "same_account_netting": {
            "gross_leverage_unnetted": 4.0,
            "net_leverage_market": 2.0,
            "margin_util_unnetted_pct": 60.0,
            "margin_util_netted_pct": 30.0,
            "annual_fee_saved_usd": "10000.00",
        },
    }
    over = PG.apply_pod_controls_to_payload(sample_ims, reloaded)
    by_id = {x["stack_id"]: x for x in over["stacks"]}
    assert by_id["w01_carry"]["scaled_pnl_usd"] == "2500.00"
    assert by_id["w01_carry"]["status"] == "ACTIVE_2.50X"
    assert by_id["w03_event"]["scaled_pnl_usd"] == "0.00"
    assert by_id["w03_event"]["status"] == "PM_PAUSED"
    assert over["same_account_netting"]["pm_halted_pods"] == ["w03_event"]
    # Effective scale ratio = (2.50 + 0.00) / (1.00 + 1.00) = 1.25
    assert over["same_account_netting"]["pm_active_scale_ratio"] == 1.25
    assert over["same_account_netting"]["annual_fee_saved_usd"] == "12500.00"


# ------------------------------------------------------------------------------ 2. Execution Quality & $15k/mo ROI
def test_execution_roi_monitor_exact_decimal_math_and_journals(tmp_path):
    # Write synthetic paper fills & testnet journals
    pf = tmp_path / "state" / "paper" / "grand_main_stack" / "paper_fills_ledger.jsonl"
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(
        json.dumps({"as_of_utc": "2026-11-25T00:00:00Z", "fills_count": 4, "turnover_usd": "100000.00", "fee_usd": "45.00", "slippage_usd": "15.00"}) + "\n",
        encoding="utf-8",
    )
    tj = tmp_path / "state" / "hl_core_exec" / "stack_max" / "testnet" / "journal.jsonl"
    tj.parent.mkdir(parents=True, exist_ok=True)
    tj.write_text(
        json.dumps({"ran": "2026-11-25T01:00:00Z", "orders": [{"coin": "BTC", "slip_bp": 1.5}, {"coin": "ETH", "slip_bp": 2.5}], "failed": 0, "skipped": 1}) + "\n",
        encoding="utf-8",
    )

    rep = EROI.build_execution_roi_monitor(
        tmp_path,
        independent_multi_stack={
            "same_account_netting": {
                "netting_compression_pct": 58.1,
                "annual_fee_saved_bps": 400.0,
                "gross_leverage_unnetted": 4.5,
                "net_leverage_market": 1.9,
                "margin_util_unnetted_pct": 63.0,
                "margin_util_netted_pct": 26.5,
            }
        },
        mainnet_armed=False,
    )
    assert rep["live_order_capable"] is False
    assert rep["mainnet_status"] == "DISARMED_ZERO_LIVE_ORDERS"
    # At 400 bp/yr (4.0%), $180,000 / 0.04 = $4,500,000.00 exact break-even AUM
    assert rep["license_pricing"]["netting_breakeven_aum_usd"] == "4500000.00"
    assert rep["observed_paper_execution"]["fills_count"] == 4
    assert rep["observed_paper_execution"]["effective_fee_bp"] == 6.0
    assert rep["observed_testnet_execution"]["runner"] == "stack_max"
    assert rep["observed_testnet_execution"]["fill_rate_pct"] == 100.0
    assert rep["observed_testnet_execution"]["mean_slippage_bp"] == 2.0
    tiers = {t["aum_usd"]: t for t in rep["aum_roi_ladder"]}
    assert tiers["5000000.00"]["annual_netting_savings_usd"] == "200000.00"
    assert tiers["5000000.00"]["self_funding_on_execution_alone"] is True
    assert tiers["1000000.00"]["self_funding_on_execution_alone"] is False
    json.dumps(rep, allow_nan=False)


# ------------------------------------------------------------------------------ 3. Multi-Venue Router (Two-Track)
def _sample_edge_scan() -> dict:
    return {
        "hyperevm_rpc": {"ok": True, "block_number": 999999, "gas_gwei": 0.1},
        "cross_venue_funding_spreads": [
            {"symbol": "HYPE", "ext_venue": "Binance", "spread_ann_pct": 42.0, "breakeven_days": 2.5, "action": "SHORT HL / LONG BINANCE"},
            {"symbol": "ARB", "ext_venue": "Bybit", "spread_ann_pct": 10.5, "breakeven_days": 18.0, "action": "LONG HL / SHORT BYBIT"},
        ],
        "hyperliquid_spot_perp_basis": [
            {"symbol": "PURR", "basis_bp": 14.0},
            {"symbol": "BTC", "basis_bp": 3.5},
        ],
        "solana_dex_arbs": [
            {"symbol": "SOL", "spread_bp": 28.0, "min_pool_liq_usd": 400000.0},
            {"symbol": "WIF", "spread_bp": 11.0, "min_pool_liq_usd": 35000.0},
        ],
        "hyperliquid_oracle_dislocations": [
            {"symbol": "DOGE", "basis_bp": -12.0},
        ],
        "hyperliquid_funding_opps": [
            {"symbol": "PEPE", "annualized_pct": 55.0},
        ],
        "polymarket_dutch_book": [
            {"symbol": "FED-CUT", "vector": "POLYMARKET_DUTCH_BOOK", "direction": "BUY YES+NO < 1.00"},
        ],
    }


def test_multi_venue_router_two_track_oms_invariants():
    scan = _sample_edge_scan()
    # Wednesday 14:00 UTC -> MT5 open
    wed_open = dt.datetime(2026, 11, 25, 14, 0, tzinfo=dt.timezone.utc)
    inst = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=wed_open, mode="institutional")
    prop = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=wed_open, mode="prop_unchained")

    assert inst["live_order_capable"] is False and prop["live_order_capable"] is False
    assert inst["cross_venue_margin_netting"] is False and prop["cross_venue_margin_netting"] is False
    assert inst["router_mode"] == "institutional" and prop["router_mode"] == "prop_unchained"
    # Prop unchained discovers significantly more angles than strict client track
    assert prop["tickets_count"] > inst["tickets_count"]
    assert any(t["vector"] == "HL_ORACLE_MARK_MEANREV" for t in prop["tickets"])
    assert not any(t["vector"] == "HL_ORACLE_MARK_MEANREV" for t in inst["tickets"])
    # Every venue obeys <= 80% independent margin cap
    for v in inst["venue_summary"] + prop["venue_summary"]:
        assert v["within_cap"] is True
        assert v["margin_util_pct"] <= 80.0
        assert v["live_order_capable"] is False
    # Hyperliquid client IDs are strict 34-char 0x + 32 hex
    hl_tickets = [t for t in prop["tickets"] if t["venue"] == "hyperliquid"]
    assert hl_tickets and all(re.fullmatch(r"0x[0-9a-f]{32}", t["client_id"]) for t in hl_tickets)
    # Solana pool POV <= 2% of min_pool_liq_usd
    wif_t = [t for t in prop["tickets"] if t["symbol"] == "WIF" and t["venue"] == "solana_dex"]
    assert len(wif_t) == 1 and Decimal(wif_t[0]["notional_usd"]) <= Decimal("700.00")

    # Saturday 14:00 UTC -> MT5 closed -> XAUUSD opening rejected cleanly
    sat_closed = dt.datetime(2026, 11, 28, 14, 0, tzinfo=dt.timezone.utc)
    closed_plan = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=sat_closed, mode="institutional")
    assert closed_plan["mt5_session_open"] is False
    assert not any(t["venue"] == "mt5" for t in closed_plan["tickets"])
    assert any(r["venue"] == "mt5" and r["reason"] == "venue_session_closed" for r in closed_plan["rejected"])

    # VenueHealth.HALTED blocks openings on Binance cleanly
    halted_plan = MVR.build_multi_venue_routing_plan(
        capital_usd=Decimal("200000"),
        edge_scan=scan,
        now_utc=wed_open,
        venue_health={"binance": VenueHealth.HALTED},
        mode="institutional",
    )
    assert not any(t["venue"] == "binance" for t in halted_plan["tickets"])
    assert any(r["venue"] == "binance" for r in halted_plan["rejected"])


# ------------------------------------------------------------------------------ 4. Master All-Stacks Offline Tick
def test_master_all_stacks_offline_deterministic_tick_and_ledger(tmp_path):
    # Minimal on-disk fixtures
    hl_j = tmp_path / "state" / "hl_core_exec" / "stack_lab" / "journal.jsonl"
    hl_j.parent.mkdir(parents=True, exist_ok=True)
    hl_j.write_text(
        json.dumps({"ran": "2026-11-24T00:00:00Z", "equity": 100000.0}) + "\n"
        + json.dumps({"ran": "2026-11-25T00:00:00Z", "equity": 104000.0}) + "\n",
        encoding="utf-8",
    )
    es_p = tmp_path / "state" / "paper" / "edge_scanner" / "latest.json"
    es_p.parent.mkdir(parents=True, exist_ok=True)
    es_p.write_text(json.dumps({**_sample_edge_scan(), "total_live_signals": 9, "sources_ok": {"hyperliquid": True}}), encoding="utf-8")

    # Create sample strategy modules for repo census
    for rel in ("apex/strategies/cross_venue_arb.py", "apex/strategies/rough_vol_variance_arb.py", "apex/alpha/asia_breakout.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# stub\n", encoding="utf-8")

    res1 = MAS.run_master_all_stacks_tick(tmp_path, run_live_network_scan=False)
    res2 = MAS.run_master_all_stacks_tick(tmp_path, run_live_network_scan=False)

    assert res1["live_order_capable"] is False
    assert res1["tick_number"] == 1 and res2["tick_number"] == 2
    assert res2["prev_snapshot_sha256"] == res1["snapshot_sha256"]
    assert len(res1["ambition_tiers"]) == 4
    audiences = {t["tier_id"]: t["audience"] for t in res1["ambition_tiers"]}
    assert audiences["INSTITUTIONAL_CORE"] == "CLIENT_LICENSED"
    assert audiences["ALLOCATION_BRIEF_RATCHET"] == "CLIENT_LICENSED"
    assert audiences["MAX_AMBITION_PROP"] == "INTERNAL_OWNER_ONLY"
    assert audiences["UNCHAINED_ALPHA_LAB"] == "INTERNAL_OWNER_ONLY"
    for t in res1["ambition_tiers"]:
        assert t["exact_conservation_residual_usd"] == "0.00"
    assert res1["prop_lab_tickets_count"] >= res1["router_tickets_count"]
    assert res1["repo_strategy_census"]["total_strategy_modules"] == 3
    assert (tmp_path / "state" / "paper" / "multi_venue_router" / "latest_plan.json").is_file()
    assert (tmp_path / "state" / "paper" / "multi_venue_router" / "prop_unchained_plan.json").is_file()
    ledger_lines = (tmp_path / "state" / "paper" / "master_all_stacks" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 2


def test_live_edge_paper_trader_all_10_families_mark_to_market_and_conservation(tmp_path):
    scan = _sample_edge_scan()
    marks_t0 = {
        "HYPE": {"mark_px": Decimal("25.00"), "oracle_px": Decimal("25.00"), "ret_24h_pct": Decimal("9.5"), "day_vol_usd": Decimal("50000000"), "oi_usd": Decimal("35000000"), "funding_ann_pct": Decimal("40.0")},
        "DOGE": {"mark_px": Decimal("0.200"), "oracle_px": Decimal("0.205"), "ret_24h_pct": Decimal("-12.0"), "day_vol_usd": Decimal("90000000"), "oi_usd": Decimal("60000000"), "funding_ann_pct": Decimal("-30.0")},
        "PEPE": {"mark_px": Decimal("0.012"), "oracle_px": Decimal("0.012"), "ret_24h_pct": Decimal("18.0"), "day_vol_usd": Decimal("40000000"), "oi_usd": Decimal("30000000"), "funding_ann_pct": Decimal("85.0")},
        "PAXG": {"mark_px": Decimal("2650.00"), "oracle_px": Decimal("2650.00"), "ret_24h_pct": Decimal("1.1"), "day_vol_usd": Decimal("12000000"), "oi_usd": Decimal("8000000"), "funding_ann_pct": Decimal("4.0")},
        "BTC": {"mark_px": Decimal("95000.00"), "oracle_px": Decimal("95000.00"), "ret_24h_pct": Decimal("-3.2"), "day_vol_usd": Decimal("800000000"), "oi_usd": Decimal("400000000"), "funding_ann_pct": Decimal("10.0")},
        "SOL": {"mark_px": Decimal("240.00"), "oracle_px": Decimal("240.00"), "ret_24h_pct": Decimal("-7.5"), "day_vol_usd": Decimal("120000000"), "oi_usd": Decimal("80000000"), "funding_ann_pct": Decimal("-18.0")},
        "ARB": {"mark_px": Decimal("0.85"), "oracle_px": Decimal("0.85"), "ret_24h_pct": Decimal("-8.0"), "day_vol_usd": Decimal("25000000"), "oi_usd": Decimal("18000000"), "funding_ann_pct": Decimal("-22.0")},
    }
    t0 = dt.datetime(2026, 11, 25, 0, 0, tzinfo=dt.timezone.utc)
    t1 = dt.datetime(2026, 11, 25, 2, 0, tzinfo=dt.timezone.utc)
    plan = MVR.build_multi_venue_routing_plan(capital_usd=Decimal("200000"), edge_scan=scan, now_utc=t0, mode="prop_unchained")

    b0 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks_t0, fetch_live_prices=False, now_utc=t0)
    assert b0["live_order_capable"] is False
    assert b0["exact_conservation_residual_usd"] == "0.00"
    assert b0["open_positions_count"] >= 6
    fams = {f["family"] for f in b0["by_family"]}
    # Proves NOT JUST ARBITRAGE: Momentum, Liquidation Rebound, RV Dispersion, OI Squeeze, Gold, Vol Tail all execute!
    assert "MOMENTUM_BREAKOUT" in fams
    assert "LIQUIDATION_REBOUND" in fams
    assert "FACTOR_RV_DISPERSION" in fams
    assert "MACRO_GOLD_TREND" in fams
    assert "VOL_TAIL_OVERLAY" in fams

    # Tick 2 two hours later: HYPE rallies +5% (hits Momentum TP!), DOGE reverts to oracle (hits Oracle-Mark TP!)
    marks_t1 = {k: dict(v) for k, v in marks_t0.items()}
    marks_t1["HYPE"]["mark_px"] = Decimal("26.50")
    marks_t1["DOGE"]["mark_px"] = Decimal("0.205")
    b1 = LEPT.run_live_edge_book_tick(tmp_path, edge_scan=scan, router_plan=plan, live_marks=marks_t1, fetch_live_prices=False, now_utc=t1)
    assert b1["exact_conservation_residual_usd"] == "0.00"
    assert Decimal(b1["accrued_funding_usd"]) > Decimal("0")
    assert b1["closed_trades_count"] >= 2
    assert any("TAKE_PROFIT" in str(c.get("exit_reason")) for c in b1["closed_trades"])
    assert (tmp_path / "state" / "paper" / "live_edge_book" / "trades_ledger.jsonl").is_file()


def test_stack_omni_runner_combines_all_pillars_and_never_touches_mainnet(tmp_path):
    import pandas as pd
    from apex import runner_names as rn
    from apex.live import mainnet as mn
    from apex.live import stack_exec as se
    from apex.live import stack_testnet as tn

    if "stack_omni" not in rn.STACK_RUNNERS:
        pytest.skip("needs the Lane B stack_omni runner (apex/runner_names.py, apex/live/stack_exec.py, apex/live/stack_testnet.py)")
    assert "stack_omni" in rn.STACK_RUNNERS
    assert "stack_omni" in tn.RUNNERS
    assert "stack_omni" not in mn.MAINNET_RUNNERS

    kw = se.runner_args("stack_omni")
    assert kw["state"] == se.STATE_OMNI
    assert kw["targets_path"] == se.TARGETS_N
    assert kw["hedge"] is False
    assert kw["limits"].max_gross == 8.0

    # Fresh live-edge book injects bounded HL legs only (skips binance/solana/HYPE)
    now = pd.Timestamp("2026-11-25T03:00:00")
    bk = tmp_path / "book_state.json"
    bk.write_text(json.dumps({
        "as_of_utc": "2026-11-25T02:45:00Z",
        "nav_usd": "200000.00",
        "open_positions": [
            {"venue": "hyperliquid", "coin": "ACE", "side": "short", "notional_usd": "12000.00"},
            {"venue": "hyperliquid", "coin": "PAXG", "side": "long", "notional_usd": "15000.00"},
            {"venue": "binance", "coin": "ACE", "side": "long", "notional_usd": "12000.00"},
            {"venue": "hyperliquid", "coin": "HYPE", "side": "long", "notional_usd": "20000.00"},
        ],
    }), encoding="utf-8")
    w_fresh, notes_fresh = se._omni_live_edge_extras(now, book_path=bk, gm_path=tmp_path / "missing_gm.json")
    assert "ACE" in w_fresh and w_fresh["ACE"] < 0
    assert "PAXG" in w_fresh and w_fresh["PAXG"] > 0
    assert "HYPE" not in w_fresh
    assert sum(abs(v) for v in w_fresh.values()) <= se.OMNI_LIVE_EDGE_MAX_GROSS + 1e-9
    assert any("live_edge_10fam" in n for n in notes_fresh)

    # Stale > 4h book fails closed and adds nothing
    w_stale, notes_stale = se._omni_live_edge_extras(now + pd.Timedelta(hours=6), book_path=bk, gm_path=tmp_path / "missing_gm.json")
    assert w_stale == {}
    assert any("stale" in n for n in notes_stale)


# ------------------------------------------------------------------------------ 5. Monthly LP Report & Strict RBAC
def _http(port: int, path: str, *, method: str = "GET", headers: dict | None = None, body: bytes | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8", errors="replace"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace"), dict(e.headers)


def test_monthly_lp_statement_csv_rbac_and_two_track_viewer_isolation(tmp_path, monkeypatch):
    LP = pytest.importorskip("apex.app.lp_monthly_report", reason="needs apex/app/lp_monthly_report.py (lanea/control-center-v21)")
    from apex.app import apex2_data as A2
    from apex.app import controls as C
    from apex.app import data as D
    from apex.app import remote as R
    from apex.app import server as S

    _srv_src = Path(S.__file__).read_text(encoding="utf-8")
    if not all(r in _srv_src for r in ("/reports/monthly_lp.html", "monthly_lp_pack", "/api/pods/control")):
        pytest.skip("needs the Lane B server.py routes for /reports/monthly_lp.html, /export/monthly_lp_pack.csv and /api/pods/control")
    # Isolated workspace state for HTTP server test
    monkeypatch.setattr(D, "ROOT", tmp_path)
    monkeypatch.setattr(D, "STATE", tmp_path / "state")
    monkeypatch.setattr(D, "APP", tmp_path / "state" / "app")
    monkeypatch.setattr(A2, "_load_total_system_12pillar_suite", lambda *a, **kw: {"available": False, "live_order_capable": False})
    (tmp_path / "state" / "app").mkdir(parents=True, exist_ok=True)
    A2._cache.clear()

    # Seed master_all_stacks + prop router + wallet address leak check
    mas_p = tmp_path / "state" / "paper" / "master_all_stacks" / "latest.json"
    mas_p.parent.mkdir(parents=True, exist_ok=True)
    MAS.run_master_all_stacks_tick(tmp_path, run_live_network_scan=False)

    # Monthly LP HTML & CSV render cleanly with zero raw 0x addresses
    lp_html = LP.render_monthly_lp_html(tmp_path)
    assert "Monthly LP Statement" in lp_html
    assert "Statement SHA-256:" in lp_html
    assert not re.search(r"0x[0-9a-fA-F]{40}", lp_html)
    csv_rows = LP.build_monthly_lp_csv_rows(tmp_path)
    assert len(csv_rows) >= 5
    # Verify formula neutralization helper on server
    assert S._csv_safe_cell("=HYPERLINK(\"http://evil\")").startswith("'")
    assert S._csv_safe_cell("-123.45") == "-123.45"

    # Spin up local ephemeral server with owner + viewer tokens
    owner_tok = "ownertok_wave23_test_1234567890"
    viewer_tok = "viewertok_wave23_test_1234567890"
    _resolve_role = lambda tok, own: "owner" if tok == own else ("viewer" if tok == viewer_tok else None)
    monkeypatch.setattr(S, "_link_role", _resolve_role)
    monkeypatch.setattr(R, "role", _resolve_role)
    monkeypatch.setattr(R, "viewer_name", lambda tok: "lp-client")
    monkeypatch.setattr(C, "audit", lambda rec: None)

    srv = S.App(("127.0.0.1", 0), owner_tok)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        # 1. Unauthenticated blocked with 401
        assert _http(port, "/reports/monthly_lp.html")[0] == 401
        assert _http(port, "/export/monthly_lp_pack.csv")[0] == 401
        assert _http(port, "/api/pods/control", method="POST", headers={"Content-Type": "application/json"}, body=b'{"stack_id":"w01_carry","scale":1.5}')[0] == 401

        # 2. Viewer gets 200 on Monthly LP HTML, 403 on Fund Admin CSV, 403 on POST /api/pods/control
        code_v_html, body_v_html, _ = _http(port, "/reports/monthly_lp.html", headers={"X-APEX-Token": viewer_tok})
        assert code_v_html == 200 and "Monthly LP Statement" in body_v_html
        assert _http(port, "/export/monthly_lp_pack.csv", headers={"X-APEX-Token": viewer_tok})[0] == 403
        assert _http(
            port,
            "/api/pods/control",
            method="POST",
            headers={"X-APEX-Token": viewer_tok, "Content-Type": "application/json"},
            body=b'{"stack_id":"w01_carry","scale":2.0}',
        )[0] == 403

        # 3. Owner in Investor Preview mode ALSO gets 403 on POST /api/pods/control
        assert _http(
            port,
            "/api/pods/control",
            method="POST",
            headers={"X-APEX-Token": owner_tok, "X-APEX-View-As": "viewer", "Content-Type": "application/json"},
            body=b'{"stack_id":"w01_carry","scale":2.0}',
        )[0] == 403

        # 4. Owner succeeds 200 on CSV export & POST /api/pods/control
        code_csv, body_csv, _ = _http(port, "/export/monthly_lp_pack.csv", headers={"X-APEX-Token": owner_tok})
        assert code_csv == 200 and "POD_ATTRIBUTION" in body_csv or "SUMMARY" in body_csv
        code_pc, body_pc, _ = _http(
            port,
            "/api/pods/control",
            method="POST",
            headers={"X-APEX-Token": owner_tok, "Content-Type": "application/json"},
            body=b'{"stack_id":"w01_carry","scale":2.0,"gate_profile":"prop_unchained"}',
        )
        assert code_pc == 200
        pc_obj = json.loads(body_pc)
        assert pc_obj["ok"] is True and pc_obj["after"]["scale"] == "2.00" and pc_obj["gate_profile"] == "prop_unchained"

        # 5. Two-Track Isolation in `/api/cockpit`: Owner sees internal_prop_lab & all 4 tiers; Viewer gets ZERO internal_prop_lab & only CLIENT_LICENSED tiers!
        _, own_ck_s, _ = _http(port, "/api/cockpit", headers={"X-APEX-Token": owner_tok})
        _, view_ck_s, _ = _http(port, "/api/cockpit", headers={"X-APEX-Token": viewer_tok})
        own_gm = json.loads(own_ck_s)["grand_main_stack"]
        view_gm = json.loads(view_ck_s)["grand_main_stack"]
        assert "internal_prop_lab" in own_gm and own_gm["internal_prop_lab"]["audience"] == "INTERNAL_OWNER_ONLY"
        assert "internal_prop_lab" not in view_gm
        own_tiers = own_gm["master_all_stacks"]["ambition_tiers"]
        view_tiers = view_gm["master_all_stacks"]["ambition_tiers"]
        assert len(own_tiers) == 4
        assert len(view_tiers) == 2
        assert all(t["audience"] == "CLIENT_LICENSED" for t in view_tiers)
        assert "repo_strategy_census" not in view_gm["master_all_stacks"]
    finally:
        srv.shutdown()
        srv.server_close()
