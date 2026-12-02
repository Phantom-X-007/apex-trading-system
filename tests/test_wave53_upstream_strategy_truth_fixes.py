"""Wave 53 (Pure Lane A): every strategy truthful AT THE UPSTREAM PRODUCER.

1. pilot_twin / netted_pilot_twin: the first close is measured against the book's own start equity, never a later-raised cap_usd
   (the owner's -82.66 % / -82.20 % "crash" on +3.95 % / +6.30 % books), plus the owner repair `--recompute-daily`.
2. hl_shadow: canonical spot by default, spot-series identity continuity, and the hedged-carry glitch quarantine
   (rotation_calm's +61.31 % -> clean +1.01 %); `_floor` without the pandas FutureWarning.
3. live_edge_paper_trader: one delta-neutral pair per coin, equal legs, hard 24-leg / 3.0x-of-NAV ceilings, 200 %/yr funding cap,
   hourly settlement accrual, $0.00 on stale / unbalanced legs, and a sticky persisted integrity audit.
4. forward_books_universal_scorer: STALE_ZERO_FEED_GUARD, BASE_EQUITY_DRIFT_GUARD, numpy-2 parquet ingestion; and
   paper_book_health_auditor.audit_all_strategy_truth over a synthetic estate.
Every test runs on tmp_path fixtures: no real state is read or written, no network.
"""
from __future__ import annotations

import datetime as dt
import inspect
import json
import warnings
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

from apex import paper_book_health_auditor as PBHA
from apex.fund import forward_books_universal_scorer as FBU
from apex.fund import hl_shadow as hs
from apex.fund import live_edge_paper_trader as LEPT
from apex.fund import netted_pilot_twin as npt
from apex.fund import pilot_twin as pt
from apex.live import oms_switches as sw

T0 = dt.datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)


# ===========================================================================
# 1. pilot_twin & netted_pilot_twin: base equity never follows a raised cap_usd
# ===========================================================================
def _owner_like_marks() -> List[Dict[str, Any]]:
    """Started at the $5,000 cap on 2026-11-22; a close per day from 2026-11-29 (cap later raised to $30,000)."""
    marks = [{"at": "2026-11-22T06:25:14", "equity": 4992.07}]
    for day, eq in (("2026-11-29", 5201.89), ("2026-11-30", 5255.60), ("2026-12-01", 5189.24)):
        marks.append({"at": f"{day}T23:30:00", "equity": eq})
    return marks


def _write_lines(p: Path, rows: List[Dict[str, Any]]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_resolve_initial_equity_prefers_persisted_then_earliest_mark_then_cap():
    marks = _owner_like_marks()
    assert pt.resolve_initial_equity(marks, {"initial_equity": 5000.0}, 30000.0) == 5000.0
    # cap raised after start: earliest mark (4992.07) is > 25 % away from 30,000 -> anchor there, never the new cap
    assert pt.resolve_initial_equity(marks, {}, 30000.0) == pytest.approx(4992.07)
    assert pt.initial_equity_source(marks, {}, 30000.0) == "earliest_mark_cap_changed_after_start"
    # cap unchanged: the venue started at the cap
    assert pt.resolve_initial_equity(marks, {}, 5000.0) == 5000.0
    assert pt.resolve_initial_equity([], {}, 5000.0) == 5000.0
    # invalid persisted / mark values are ignored, never trusted
    bad = [{"at": "2026-11-21T00:00:00", "equity": float("nan")}, {"at": "2026-11-21T01:00:00", "equity": -5},
           {"at": "garbage", "equity": 1.0}, {"at": "2026-11-21T02:00:00", "equity": True}] + marks
    assert pt.resolve_initial_equity(bad, {"initial_equity": float("inf")}, 30000.0) == pytest.approx(4992.07)
    with pytest.raises(ValueError):
        pt.resolve_initial_equity([], {}, float("nan"))


def test_daily_closes_against_resolved_base_restore_the_truthful_return():
    marks = _owner_like_marks()
    now = pd.Timestamp("2026-12-02 06:00")
    first = pd.Timestamp("2026-11-22")
    buggy = pt.daily_closes(marks, first, 30000.0, now)
    assert buggy["net"].iloc[0] == pytest.approx(5201.89 / 30000 - 1)            # the -82.66 % fake crash
    fixed = pt.daily_closes(marks, first, pt.resolve_initial_equity(marks, {}, 30000.0), now)
    assert fixed["net"].iloc[0] == pytest.approx(5201.89 / 4992.07 - 1)
    assert float((1 + fixed["net"]).prod() - 1) == pytest.approx(5189.24 / 4992.07 - 1)   # +3.95 %


def test_persist_initial_equity_is_written_once_and_never_moved(tmp_path):
    ideas = tmp_path / "paper_ideas"
    ideas.mkdir()
    start = {"book": "pilot_twin", "switched_on": "2026-11-21T05:50:54", "first_day": "2026-11-22"}
    (ideas / "pilot_twin_start.json").write_text(json.dumps(start), encoding="utf-8")
    rec = pt.persist_initial_equity(ideas, "pilot_twin", start, [], 5000.0)          # first run: the venue starts at the cap
    assert rec["initial_equity"] == 5000.0 and rec["initial_equity_source"] == "cfg_cap_usd"
    stored = json.loads((ideas / "pilot_twin_start.json").read_text(encoding="utf-8"))
    assert stored["initial_equity"] == 5000.0
    again = pt.persist_initial_equity(ideas, "pilot_twin", stored, _owner_like_marks(), 30000.0)   # cap raised later
    assert again["initial_equity"] == 5000.0
    assert pt.resolve_initial_equity(_owner_like_marks(), again, 30000.0) == 5000.0


def test_tick_sources_use_resolved_base_not_todays_cap():
    for mod in (pt, npt):
        src = inspect.getsource(mod.tick)
        assert 'float(cfg["cap_usd"]), now)' not in src
        assert "resolve_initial_equity(marks, start" in src
        assert "persist_initial_equity(" in src


def _seed_owner_book(ideas: Path, name: str) -> Path:
    ideas.mkdir(parents=True, exist_ok=True)
    (ideas / f"{name}_start.json").write_text(json.dumps({"book": name, "first_day": "2026-11-22"}), encoding="utf-8")
    _write_lines(ideas / f"{name}_marks.jsonl", _owner_like_marks())
    old = pd.DataFrame({"net": [5201.89 / 30000 - 1, 0.010325, -0.012627], "equity": [5201.89, 5255.60, 5189.24], "span": [8, 1, 1]},
                       index=pd.to_datetime(["2026-11-29", "2026-11-30", "2026-12-01"]))
    p = ideas / f"{name}_daily.parquet"
    old.to_parquet(p)
    return p


def test_recompute_daily_dry_run_never_writes_and_write_repairs_with_backup(tmp_path):
    ideas = tmp_path / "paper_ideas"
    p = _seed_owner_book(ideas, "pilot_twin")
    before = p.read_bytes()
    now = pd.Timestamp("2026-12-02 06:00")
    dry = pt.recompute_daily_from_marks(ideas, "pilot_twin", 30000.0, now=now)
    assert dry["status"] == "dry_run" and dry["changed"] is True
    assert dry["old_first_net"] == pytest.approx(-0.826604, abs=1e-6)
    assert dry["new_total_return"] == pytest.approx(5189.24 / 4992.07 - 1, abs=1e-6)
    assert p.read_bytes() == before
    assert not (ideas / "pilot_twin_daily.parquet.pre_recompute").exists()
    assert "initial_equity" not in json.loads((ideas / "pilot_twin_start.json").read_text(encoding="utf-8"))

    done = pt.recompute_daily_from_marks(ideas, "pilot_twin", 30000.0, now=now, write=True)
    assert done["status"] == "written"
    assert (ideas / "pilot_twin_daily.parquet.pre_recompute").read_bytes() == before
    new = pd.read_parquet(p)
    assert float(new["net"].min()) > -0.05                                     # no fake crash day remains
    assert float((1 + new["net"]).prod() - 1) == pytest.approx(5189.24 / 4992.07 - 1)
    assert json.loads((ideas / "pilot_twin_start.json").read_text(encoding="utf-8"))["initial_equity"] == pytest.approx(4992.07)
    assert pt.recompute_daily_from_marks(ideas, "missing_book", 30000.0)["status"] == "no_start_record"


def test_recompute_cli_defaults_to_dry_run(tmp_path, monkeypatch, capsys):
    ideas = tmp_path / "paper_ideas"
    p = _seed_owner_book(ideas, "netted_pilot_twin")
    before = p.read_bytes()
    monkeypatch.setattr(pt.mn, "config", lambda: {"cap_usd": 30000})
    assert pt.main(["--recompute-daily", "--book", "netted_pilot_twin", "--ideas", str(ideas)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["book"] == "netted_pilot_twin" and out[0]["status"] == "dry_run"
    assert p.read_bytes() == before


# ===========================================================================
# 2. hl_shadow: canonical spot by default, series identity, glitch quarantine
# ===========================================================================
ROTATION_CALM_OWNER = [0.000703, 0.000308, 0.000021, 0.000138, 0.000515, -0.000368, 0.000139, 0.003068, -0.001456, -0.000889,
                       0.000226, -0.001785, 0.000523, -0.000458, 0.002177, -0.122502, 0.0, 0.0, 0.0, -0.000367, 0.057519, 0.077048,
                       0.007567, 0.597875, 0.0, 0.0]


def _rotation_series() -> pd.Series:
    return pd.Series(ROTATION_CALM_OWNER, index=pd.date_range("2026-11-05", periods=len(ROTATION_CALM_OWNER), freq="D"))


def test_glitch_guard_quarantines_owner_rotation_calm_to_clean_one_percent():
    g = hs.hedged_carry_glitch_guard(_rotation_series())
    assert g["data_integrity"] == hs.DATA_INTEGRITY_POISONED == "POISONED_GLITCH_QUARANTINED"
    assert g["flagged_glitch_days"] == ["2026-11-20", "2026-11-28"]
    assert g["flagged_suspect_days"] == ["2026-11-25", "2026-11-26"]
    assert g["clean_days"] == 22
    assert g["clean_return_excluding_glitches"] == pytest.approx(0.0101, abs=2e-4)
    out = hs.verdict_yield(_rotation_series())
    assert out["total_return"] == g["clean_return_excluding_glitches"]
    assert out["total_return_raw_unquarantined"] == pytest.approx(0.61312, abs=1e-5)
    assert out["verdict"] == "FAILED"                                   # the registered rule's verdict stands (never upgraded)
    assert out["verdict_excluding_glitches"] == "COLLECTING"
    assert hs.HEDGED_CARRY_MAX_ABS_DAILY_RET == 0.10


def test_glitch_guard_never_lets_a_glitched_record_be_a_candidate_and_leaves_clean_records_alone():
    i = pd.date_range("2026-11-05", periods=7 * 12, freq="D")
    clean = pd.Series(3e-4 + np.random.default_rng(53).normal(0, 1e-5, len(i)), index=i)
    out = hs.verdict_yield(clean)
    assert out["verdict"] == "CANDIDATE" and out["data_integrity"] == "CLEAN"
    assert "total_return_raw_unquarantined" not in out
    spiked = clean.copy()
    spiked.iloc[40] = 0.30                                              # one +30 % day on a hedged carry book
    out = hs.verdict_floor(spiked)
    assert out["data_integrity"] == "POISONED_GLITCH_QUARANTINED"
    assert out["verdict"] == "COLLECTING"
    suspect = clean.copy()
    suspect.iloc[40] = 0.06
    out = hs.verdict_yield(suspect)
    assert out["data_integrity"] == "SUSPECT_SPIKES_FLAGGED" and out["verdict"] != "CANDIDATE"


def test_floor_accepts_a_one_column_frame_without_future_warning():
    df = _rotation_series().to_frame("net")
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        out = hs._floor(df)
        hs.verdict_yield(df)
    assert out["total_return"] == pytest.approx(0.61312, abs=1e-5)


def test_refresh_pairs_requires_canonical_spot_by_default_and_run_passes_it():
    assert inspect.signature(hs.refresh_pairs).parameters["require_canonical_spot"].default is True
    assert "require_canonical_spot=True" in inspect.getsource(hs._run)


def _tok(i, name, canon=True, full=None):
    return {"index": i, "name": name, "isCanonical": canon, "fullName": full or name, "tokenId": f"0x{i:02x}"}


def _refresh_fixture(tmp_path, monkeypatch, *, enabled, spot_close, kw):
    monkeypatch.setattr(sw, "CANONICAL_SPOT_ONLY", enabled)
    monkeypatch.setattr(hs, "PAIRS", {"HYPE": "HYPE", "XMR": "XMR1", "PURR": "PURR"})
    idx = pd.date_range("2026-11-18", periods=2, freq="D")

    def frame(sp, pp):
        df = pd.DataFrame({"spot": [sp, sp], "usd": [5e5, 5e5], "perp": [pp, pp], "h": [pp, pp], "l": [pp, pp]}, index=idx)
        df.attrs["funding"] = pd.Series([0.0001, 0.0001], index=idx)
        return df
    monkeypatch.setattr(hs, "load_pairs", lambda quiet=True: {"HYPE": frame(20.0, 20.0), "XMR": frame(0.5, 350.0), "PURR": frame(0.2, 0.2)})
    meta = {"tokens": [_tok(0, "USDC"), _tok(1, "HYPE"), _tok(2, "XMR1", False, "Wagyu.xyz XMR"), _tok(3, "PURR")],
            "universe": [{"name": "@1", "tokens": [1, 0]}, {"name": "@2", "tokens": [2, 0]}, {"name": "@3", "tokens": [3, 0]}]}
    ctx = [{"coin": "@1", "dayNtlVlm": "5000000", "midPx": "20.0"}, {"coin": "@2", "dayNtlVlm": "1000000", "midPx": "350.0"},
           {"coin": "@3", "dayNtlVlm": "1000000", "midPx": "0.2"}]
    t = int(pd.Timestamp("2026-11-19").timestamp() * 1000)

    def fetch(body):
        if body["type"] == "spotMetaAndAssetCtxs":
            return [meta, ctx]
        if body["type"] == "allMids":
            return {"HYPE": "20.0", "XMR": "350.0", "PURR": "0.20"}
        if body["type"] == "candleSnapshot":
            coin = body["req"]["coin"]
            close = spot_close.get(coin, "20.0")
            return [{"t": t, "c": close, "v": "10000", "h": "21.0", "l": "19.0"}]
        if body["type"] == "fundingHistory":
            return [{"time": t, "fundingRate": "0.0001"}]
        raise AssertionError(body["type"])
    now = int(pd.Timestamp("2026-11-20 12:00").timestamp() * 1000)
    return hs.refresh_pairs(now, fetch, root=tmp_path / "pairs", **kw)


def test_refresh_pairs_default_drops_non_canonical_even_with_the_switch_off(tmp_path, monkeypatch):
    rejected: Dict[str, str] = {}
    out = _refresh_fixture(tmp_path, monkeypatch, enabled=False, spot_close={"@3": "0.2", "PURR": "0.2"}, kw={"rejected": rejected})
    assert "XMR" not in out and "HYPE" in out
    assert "non-canonical" in rejected["XMR"]
    legacy = _refresh_fixture(tmp_path / "legacy", monkeypatch, enabled=False, spot_close={"@3": "0.2", "PURR": "0.2"},
                              kw={"require_canonical_spot": False})
    assert "XMR" in legacy                                              # explicit legacy opt-out only


def test_refresh_pairs_refuses_a_spliced_or_depegged_spot_series(tmp_path, monkeypatch):
    rejected: Dict[str, str] = {}
    # the HYPE spot market prints 32.0 against a 20.0 perp in the refreshed window (+60 %): a spliced / glitched spot leg
    out = _refresh_fixture(tmp_path, monkeypatch, enabled=True, spot_close={"@1": "32.0", "@3": "0.2", "PURR": "0.2"},
                           kw={"rejected": rejected})
    assert "HYPE" not in out and "PURR" in out
    assert "basis" in rejected["HYPE"] and "breaks" in rejected["HYPE"]
    idx = pd.date_range("2026-11-01", periods=3, freq="D")
    ok = pd.DataFrame({"spot": [10.0, 10.1, 10.05], "perp": [10.0, 10.0, 10.0]}, index=idx)
    assert hs.spot_series_break(ok, idx[0], 0.05) is None
    assert "non-positive" in hs.spot_series_break(ok.assign(spot=[10.0, 0.0, 10.0]), idx[0], 0.05)
    assert hs.spot_series_break(ok.assign(spot=[10.0, 16.0, 10.0]), idx[2], 0.05) is None    # outside the checked window


# ===========================================================================
# 3. live_edge_paper_trader: pairs, ceilings, realistic funding, integrity audit
# ===========================================================================
def _scan(spreads: List[Dict[str, Any]] | None = None, as_of: str = "2026-11-29T00:00:00Z") -> Dict[str, Any]:
    return {"as_of_utc": as_of, "cross_venue_funding_spreads": spreads or [], "hyperliquid_funding_opps": [],
            "hyperliquid_oracle_dislocations": [], "hyperliquid_spot_perp_basis": [], "solana_dex_arbs": [],
            "polymarket_dutch_book": [], "polymarket_catalysts": []}


def _mark(px: str = "25.00") -> Dict[str, Decimal]:
    return {"mark_px": Decimal(px), "oracle_px": Decimal(px), "ret_24h_pct": Decimal("0"), "day_vol_usd": Decimal("1000000"),
            "oi_usd": Decimal("1000000"), "funding_ann_pct": Decimal("0")}


def _xarb_row(hl: float, ext: float, venue: str = "Binance", sym: str = "HYPE") -> Dict[str, Any]:
    return {"symbol": sym, "ext_venue": venue, "hl_ann_pct": hl, "ext_ann_pct": ext, "spread_ann_pct": hl - ext,
            "action": f"SHORT HL / LONG {venue.upper()}" if hl > ext else f"LONG HL / SHORT {venue.upper()}", "breakeven_days": 2.0}


def _xt(venue: str, side: str, notional: str = "10000.00", sym: str = "HYPE") -> Dict[str, Any]:
    return {"vector": "CROSS_VENUE_FUNDING_ARB", "venue": venue, "symbol": sym, "side": side, "notional_usd": notional,
            "est_one_way_cost_bp": 6.5}


def _tick(root: Path, scan, tickets, marks, now):
    return LEPT.run_live_edge_book_tick(root, edge_scan=scan, router_plan={"tickets": tickets}, live_marks=marks,
                                        fetch_live_prices=False, now_utc=now)


def test_xarb_pair_is_one_hl_leg_one_ext_leg_equal_notional(tmp_path):
    out = _tick(tmp_path, _scan([_xarb_row(50.0, 10.0)]), [_xt("hyperliquid", "short", "10000.00"), _xt("binance", "long", "8000.00")],
                {"HYPE": _mark()}, T0)
    legs = [p for p in out["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"]
    assert len(legs) == 2 and {p["venue"] for p in legs} == {"hyperliquid", "binance"}
    assert {p["notional_usd"] for p in legs} == {"8000.00"}              # strict delta neutrality
    assert {p["side"] for p in legs} == {"long", "short"}
    assert out["exact_conservation_residual_usd"] == "0.00"


@pytest.mark.parametrize("row, tickets", [
    # ext venue's own rate missing (bare spread only): no live two-leg funding -> no pair
    ({"symbol": "HYPE", "ext_venue": "Binance", "spread_ann_pct": 40.0, "action": "SHORT HL / LONG BINANCE"},
     [_xt("hyperliquid", "short"), _xt("binance", "long")]),
    # adverse direction: the spread pays SHORT HL, the tickets are LONG HL
    (_xarb_row(50.0, 10.0), [_xt("hyperliquid", "long"), _xt("binance", "short")]),
    # no Hyperliquid leg at all
    (_xarb_row(50.0, 10.0), [_xt("bybit", "short"), _xt("binance", "long")]),
])
def test_xarb_pair_refused_without_live_rates_against_the_spread_or_without_hl_leg(tmp_path, row, tickets):
    out = _tick(tmp_path, _scan([row]), tickets, {"HYPE": _mark()}, T0)
    assert [p for p in out["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"] == []


def test_funding_is_capped_at_200pct_and_accrues_only_whole_hourly_settlements(tmp_path):
    scan = _scan([_xarb_row(1010.0, 10.0)])                             # a fleeting 1000 %/yr snapshot (500 % per leg)
    b0 = _tick(tmp_path, scan, [_xt("hyperliquid", "short"), _xt("binance", "long")], {"HYPE": _mark()}, T0)
    legs = [p for p in b0["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"]
    assert all(p["live_funding_ann_pct"] == 200.0 and p["funding_capped"] is True for p in legs)
    for minutes in (15, 30, 45):                                        # micro ticks inside the first hour accrue nothing
        bm = _tick(tmp_path, scan, [], {"HYPE": _mark()}, T0 + timedelta(minutes=minutes))
        assert bm["accrued_funding_usd"] == "0.00"
    b1 = _tick(tmp_path, scan, [], {"HYPE": _mark()}, T0 + timedelta(minutes=65))
    # exactly one settlement at the capped rate: 2 legs x round(10,000 x 200 % / 8760, 2) = 2 x 2.28
    assert Decimal(b1["accrued_funding_usd"]) == Decimal("4.56")
    b2 = _tick(tmp_path, scan, [], {"HYPE": _mark()}, T0 + timedelta(hours=72))   # a 71 h gap is clamped to 24 settlements
    per_leg_24h = (Decimal("10000") * Decimal("2") * Decimal("24") / Decimal("8760")).quantize(Decimal("0.01"))
    assert Decimal(b2["accrued_funding_usd"]) == Decimal("4.56") + 2 * per_leg_24h
    assert b2["exact_conservation_residual_usd"] == "0.00"


def _legacy_book(root: Path, positions: List[Dict[str, Any]], **over: Any) -> None:
    st = root / "state" / "paper" / "live_edge_book"
    st.mkdir(parents=True, exist_ok=True)
    body = {"schema_version": LEPT.SCHEMA_VERSION, "execution_mode": LEPT.EXECUTION_MODE, "live_order_capable": False,
            "started_utc": "2026-11-25T00:00:00Z", "as_of_utc": "2026-11-29T00:00:00Z", "ticks": 10,
            "starting_capital_usd": "200000.00", "realized_pnl_usd": "0.00", "accrued_funding_usd": "0.00",
            "unrealized_pnl_usd": "0.00", "total_fees_usd": "0.00", "extracted_profit_vault_usd": "0.00",
            "partial_harvests_count": 0, "nav_usd": "200000.00", "wins": 0, "losses": 0, "open_positions": positions,
            "closed_trades": [], "equity_curve": []}
    body.update(over)
    (st / "book_state.json").write_text(json.dumps(body), encoding="utf-8")


def _leg(pid: str, venue: str, side: str, sym: str = "HYPE", notional: str = "10000.00", key: str = "HYPE:BINANCE",
         vector: str = "CROSS_VENUE_FUNDING_ARB", opened: str = "2026-11-28T23:54:00Z") -> Dict[str, Any]:
    return {"position_id": pid, "vector": vector, "venue": venue, "symbol": sym, "coin": sym, "side": side, "notional_usd": notional,
            "qty": "400", "entry_fill_px": "25.0", "mark_px": "25.0", "entry_basis_bp": "0.00", "one_way_cost_bp": 6.5,
            "entry_fee_usd": "0.00", "funding_earned_usd": "0.00", "xarb_key": key, "opened_utc": opened}


def test_legacy_unbalanced_stacks_and_orphans_accrue_zero_and_are_flattened(tmp_path):
    _legacy_book(tmp_path, [
        _leg("i1", "hyperliquid", "short", "INIT", key="INIT:BYBIT"), _leg("i2", "bybit", "long", "INIT", key="INIT:BYBIT"),
        _leg("i3", "binance", "long", "INIT", key="INIT:BYBIT"),                                  # 1 short + 2 longs
        _leg("j1", "hyperliquid", "long", "JELLY", key="JELLY:BYBIT"),                             # orphan single leg
        _leg("h1", "hyperliquid", "short"), _leg("h2", "binance", "long"),                         # one valid pair
    ])
    scan = _scan([_xarb_row(90.0, 10.0, "Bybit", "INIT"), _xarb_row(110.0, 10.0, "Bybit", "JELLY"), _xarb_row(50.0, 10.0)])
    out = _tick(tmp_path, scan, [], {"INIT": _mark(), "JELLY": _mark(), "HYPE": _mark()}, T0 + timedelta(hours=1))
    reasons = {c["symbol"]: c["exit_reason"] for c in out["closed_trades"]}
    assert reasons == {"INIT": "XARB_STACKED_LEGS_3_FLATTENED", "JELLY": "XARB_ORPHAN_LEG_FLATTENED"}
    assert all(Decimal(c["funding_earned_usd"]) == 0 for c in out["closed_trades"])
    left = [p for p in out["open_positions"] if p["vector"] == "CROSS_VENUE_FUNDING_ARB"]
    assert {p["position_id"] for p in left} == {"h1", "h2"}
    # only the valid pair earns: 1 settlement (00:00 -> 01:00 crossed) at 20 %/leg on $10k = 0.23 per leg
    assert Decimal(out["accrued_funding_usd"]) == Decimal("0.46")
    assert out["exact_conservation_residual_usd"] == "0.00"
    assert LEPT.xarb_pair_problem("HYPE", [_leg("a", "hyperliquid", "short"), _leg("b", "binance", "long", notional="9000.00")]) == "UNEQUAL_NOTIONAL"
    assert LEPT.xarb_pair_problem("HYPE", [_leg("a", "hyperliquid", "short"), _leg("b", "binance", "short")]) == "SAME_SIDE"


def test_hard_ceilings_refuse_openings_above_24_legs(tmp_path):
    wall = [_leg(f"w{i}", "hyperliquid", "short", f"W{i}", "1000.00", key="", vector="HL_ORACLE_MARK_MEANREV") for i in range(24)]
    for w in wall:
        w["entry_fill_px"] = "100.0"
    _legacy_book(tmp_path, wall)
    marks = {f"W{i}": _mark("100.0") for i in range(24)}
    marks.update({"HYPE": _mark()})
    tk = {"vector": "MOMENTUM_BREAKOUT", "venue": "hyperliquid", "symbol": "HYPE", "side": "long", "notional_usd": "5000.00",
          "est_one_way_cost_bp": 6.5}
    out = _tick(tmp_path, _scan(), [tk], marks, T0 + timedelta(minutes=5))
    assert out["open_positions_count"] == 24
    assert not any(p["vector"] == "MOMENTUM_BREAKOUT" for p in out["open_positions"])


def test_gross_ceiling_is_three_x_of_min_nav_and_start(tmp_path):
    big = _leg("g1", "hyperliquid", "short", "BIG", "290000.00", key="", vector="HL_ORACLE_MARK_MEANREV")
    big["entry_fill_px"] = "100.0"
    _legacy_book(tmp_path, [big], realized_pnl_usd="-100000.00", nav_usd="100000.00")   # NAV halved -> 3.0x of $100k = $300k
    tk = {"vector": "MOMENTUM_BREAKOUT", "venue": "hyperliquid", "symbol": "HYPE", "side": "long", "notional_usd": "50000.00",
          "est_one_way_cost_bp": 6.5}
    out = _tick(tmp_path, _scan(), [tk], {"BIG": _mark("100.0"), "HYPE": _mark()}, T0 + timedelta(minutes=5))
    assert Decimal(out["gross_notional_usd"]) <= Decimal("300000.00")
    mom = [p for p in out["open_positions"] if p["vector"] == "MOMENTUM_BREAKOUT"]
    assert mom and Decimal(mom[0]["notional_usd"]) <= Decimal("10000.00")       # scaled into the remaining room only


def test_integrity_audit_flags_owner_like_book_is_sticky_and_clears_on_reset():
    positions = [_leg("i1", "hyperliquid", "short", "INIT", "12000.00", "INIT:BYBIT"), _leg("i2", "bybit", "long", "INIT", "12000.00", "INIT:BYBIT"),
                 _leg("i3", "binance", "long", "INIT", "12000.00", "INIT:BYBIT")]
    positions += [_leg(f"p{i}", "hyperliquid", "long", f"P{i}", "14000.00", key="", vector="POLYMARKET_EVENT_ALPHA") for i in range(55)]
    for p in positions[:3]:
        p["live_funding_ann_pct"] = 1134.73
    book = {"started_utc": "2026-11-25T02:22:25Z", "as_of_utc": "2026-12-02T05:40:18Z", "starting_capital_usd": "200000.00",
            "nav_usd": "242747.06", "accrued_funding_usd": "49613.86", "open_positions": positions}
    a = LEPT.audit_book_state_integrity(book)
    assert a["integrity_status"] == LEPT.INTEGRITY_STATUS_INFLATED == "PRE_FIX_INFLATED_NEEDS_CLEAN_RESET"
    assert {"UNBALANCED_XARB_STACK", "OPEN_POSITIONS_ABOVE_CAP", "GROSS_LEVERAGE_ABOVE_CAP", "FUNDING_RATE_ABOVE_REALISTIC_CAP",
            "FUNDING_YIELD_ABOVE_PHYSICAL_BOUND"} <= set(a["issue_codes"])
    assert Decimal(a["return_pct_excluding_accrued_funding"]) < 0 < Decimal(a["return_pct_reported"])
    json.dumps(a, allow_nan=False)
    # positions cleaned up, same book (same started_utc): still flagged, funding booked while inflated stays in NAV
    cleaned = {**book, "open_positions": [], "accrued_funding_usd": "100.00", "nav_usd": "200100.00", "integrity_audit": a}
    b = LEPT.audit_book_state_integrity(cleaned)
    assert b["integrity_status"] == LEPT.INTEGRITY_STATUS_INFLATED and b["issue_codes"] == ["PRIOR_INFLATION_UNRESOLVED"]
    assert b["first_flagged_utc"] == a["first_flagged_utc"]
    reset = {**cleaned, "started_utc": "2026-12-03T00:00:00Z", "as_of_utc": "2026-12-03T01:00:00Z"}
    assert LEPT.audit_book_state_integrity(reset)["integrity_status"] == LEPT.INTEGRITY_STATUS_CLEAN


def test_tick_persists_integrity_audit_inside_the_sealed_book(tmp_path):
    out = _tick(tmp_path, _scan([_xarb_row(50.0, 10.0)]), [_xt("hyperliquid", "short"), _xt("binance", "long")], {"HYPE": _mark()}, T0)
    assert out["integrity_audit"]["integrity_status"] == LEPT.INTEGRITY_STATUS_CLEAN
    disk = json.loads((tmp_path / "state" / "paper" / "live_edge_book" / "book_state.json").read_text(encoding="utf-8"))
    assert disk["integrity_audit"] == out["integrity_audit"]
    assert LEPT.MAX_OPEN_POSITIONS == 24 and LEPT.MAX_GROSS_LEVERAGE == Decimal("3.0")
    assert LEPT.MAX_REALISTIC_FUNDING_ANN_PCT == Decimal("200")


def test_funding_settlements_due_is_pure_and_bounded():
    t = dt.datetime(2026, 11, 29, 10, 40, tzinfo=timezone.utc)
    assert LEPT.funding_settlements_due(dt.datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc), t) == (0, dt.datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc))
    n, through = LEPT.funding_settlements_due(dt.datetime(2026, 11, 29, 7, 0, tzinfo=timezone.utc), t)
    assert n == 3 and through == dt.datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    n, _ = LEPT.funding_settlements_due(dt.datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc), t)
    assert n == LEPT.MAX_FUNDING_ACCRUAL_GAP_H
    assert LEPT.cap_funding_ann_pct(Decimal("-900")) == (Decimal("-200"), True)
    assert LEPT.cap_funding_ann_pct(Decimal("42")) == (Decimal("42"), False)


# ===========================================================================
# 4. forward_books_universal_scorer guards & whole-estate truth audit
# ===========================================================================
def _pts(rets: List[str], start: str = "2026-11-01") -> List[FBU.DailyReturnPoint]:
    days = pd.date_range(start, periods=len(rets), freq="D")
    return [FBU.DailyReturnPoint(day=str(d.date()), raw_return=Decimal(r)) for d, r in zip(days, rets)]


def _spec(name: str = "ma50_trend") -> FBU.BookSpec:
    return next(s for s in FBU.discover_active_and_retired_books().active_books if s.name == name)


def test_stale_zero_feed_guard_and_base_equity_drift_guard():
    g = FBU.stale_zero_feed_guard([Decimal("0.01")] * 10 + [Decimal("0")] * 5)
    assert g["stale_zero_feed_flagged"] is True and g["trailing_zero_days"] == 5
    g = FBU.stale_zero_feed_guard([Decimal("0"), Decimal("0.01")] * 3 + [Decimal("0")])
    assert g["stale_zero_feed_flagged"] is True and g["zero_day_share_pct"] == "57.14"
    assert FBU.stale_zero_feed_guard([Decimal("0.01")] * 6 + [Decimal("0")] * 4)["stale_zero_feed_flagged"] is False
    d = FBU.base_equity_drift_guard(_pts(["0.001", "-0.8266", "0.0103"]))
    assert d["base_equity_drift_flagged"] is True and d["base_equity_drift_days"][0]["raw_bar_return_pct"] == "-82.6600"
    assert FBU.base_equity_drift_guard(_pts(["-0.35"]))["base_equity_drift_flagged"] is False


def test_score_single_book_flags_flat_and_drift_and_never_proves_a_flat_book():
    rets = ["0.004"] * 40 + ["0"] * 6
    rec = FBU.score_single_book(_spec(), _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("state/fund/estate",))
    assert rec["truth_flag"] == FBU.TRUTH_FLAG_FLAT_OR_NO_SIGNALS == "FLAT_OR_NO_SIGNALS"
    assert rec["forward_verdict"] == FBU.VERDICT_COLLECTING             # +17 % / Sharpe-rich but flat for 6 days: not proven
    drift = FBU.score_single_book(_spec(), _pts(["0.001"] * 5 + ["-0.8266"] + ["0.001"] * 3),
                                  data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("state/fund/paper_ideas",))
    assert drift["truth_flag"] == FBU.TRUTH_FLAG_BASE_EQUITY_DRIFT
    assert FBU.TRUTH_FLAG_SCALE_ANOMALY in drift["truth_flags"] and drift["forward_verdict"] == FBU.VERDICT_ANOMALY_FLAGGED


def test_numpy2_parquet_state_ledgers_are_ingested_not_silently_replaced(tmp_path):
    assert FBU._dec_parse(np.float64(0.0007027724503059776)) == Decimal("0.0007027724503059776")
    assert PBHA._parse_decimal_strict(np.float64(0.0123)) == Decimal("0.0123")
    est = tmp_path / "state" / "fund" / "estate"
    est.mkdir(parents=True)
    pd.DataFrame({"net": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]}, index=pd.date_range("2026-11-20", periods=6, freq="D")).to_parquet(
        est / "ma50_trend_daily.parquet")
    pts, domain = FBU.load_existing_state_ledger("ma50_trend", tmp_path / "state")
    assert domain == "state/fund/estate" and len(pts) == 6
    ledger = FBU.build_forward_books_universal_ledger(state_dir=tmp_path / "state", data_dir=tmp_path / "data")
    row = ledger["books_by_name"]["ma50_trend"]
    assert row["data_origin"] == FBU.ORIGIN_REAL_STATE and row["truth_flag"] == "FLAT_OR_NO_SIGNALS"
    assert ledger["summary"]["stale_zero_feed_flagged_count"] >= 1
    assert FBU.verify_forward_books_ledger(ledger) is True
    tampered = json.loads(json.dumps(ledger))
    tampered["summary"]["stale_zero_feed_flagged_count"] += 1
    digest = FBU.compute_ledger_sha256(tampered)
    tampered["snapshot_sha256"] = tampered["content_sha256"] = digest
    assert FBU.verify_forward_books_ledger(tampered) is False


def _estate(root: Path) -> None:
    fund = root / "state" / "fund"
    ideas = fund / "paper_ideas"
    ideas.mkdir(parents=True)
    pd.DataFrame({"net": [5201.89 / 30000 - 1, 0.010325, -0.012627], "equity": [5201.89, 5255.60, 5189.24], "span": [8, 1, 1]},
                 index=pd.to_datetime(["2026-11-29", "2026-11-30", "2026-12-01"])).to_parquet(ideas / "pilot_twin_daily.parquet")
    _write_lines(ideas / "pilot_twin_marks.jsonl", _owner_like_marks())
    hl = fund / "hl_shadow"
    hl.mkdir(parents=True)
    _rotation_series().to_frame("net").to_parquet(hl / "rotation_calm_daily.parquet")
    est = fund / "estate"
    est.mkdir(parents=True)
    pd.DataFrame({"net": [0.0] * 13}, index=pd.date_range("2026-11-18", periods=13, freq="D")).to_parquet(est / "ma50_trend_daily.parquet")
    pd.DataFrame({"net": [0.001, -0.0005, 0.002, 0.0007]}, index=pd.date_range("2026-11-18", periods=4, freq="D")).to_parquet(
        est / "clean_book_daily.parquet")
    le = root / "state" / "paper" / "live_edge_book"
    le.mkdir(parents=True)
    legs = [_leg("i1", "hyperliquid", "short", "INIT"), _leg("i2", "bybit", "long", "INIT"), _leg("i3", "binance", "long", "INIT")]
    (le / "book_state.json").write_text(json.dumps({"started_utc": "2026-11-25T00:00:00Z", "as_of_utc": "2026-12-02T00:00:00Z",
                                                    "starting_capital_usd": "200000.00", "nav_usd": "242747.06",
                                                    "accrued_funding_usd": "49613.86", "open_positions": legs,
                                                    "live_order_capable": False}), encoding="utf-8")
    (root / "state" / "max_profit_cherry_pick.json").write_text(json.dumps({
        "overfit_audit": {"honest_promotion_verdict": "OOS_POSITIVE_BUT_NOT_YET_PROMOTABLE", "cost_stress_2x_survives": False,
                          "firm_trial_dsr": "0.0172"},
        "individual_strategies": [{"strategy_id": "SPOT_PERP_BASIS_CARRY_DN", "oos_sharpe": "9.8765"}],
        "portfolios": {"P2_OOS_CHERRY_PICKED_ALPHA_1X": {"total_return_pct": "15.26"}}}), encoding="utf-8")


def _snapshot_tree(root: Path) -> Dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_audit_all_strategy_truth_reports_every_book_honestly_and_read_only(tmp_path):
    _estate(tmp_path)
    before = _snapshot_tree(tmp_path)
    r = PBHA.audit_all_strategy_truth(tmp_path)
    assert _snapshot_tree(tmp_path) == before                           # strictly read-only: nothing written or changed
    by = {b["book"]: b for b in r["books"]}
    assert by["pilot_twin"]["truth_status"] == "BASE_EQUITY_DRIFT_CAP_CHANGE"
    assert by["pilot_twin"]["clean_return_basis"] == "EQUITY_PATH_FROM_EARLIEST_MARK"
    assert Decimal(by["pilot_twin"]["clean_return_pct"]) == Decimal("3.95")
    assert by["rotation_calm"]["truth_status"] == "POISONED_GLITCH_QUARANTINED"
    assert Decimal(by["rotation_calm"]["clean_return_pct"]) == Decimal("1.01")
    assert Decimal(by["rotation_calm"]["raw_return_pct"]) == Decimal("61.31")
    assert by["ma50_trend"]["truth_status"] == "FLAT_OR_NO_SIGNALS"
    assert by["clean_book"]["truth_status"] == "TRUTHFUL"
    assert by["live_edge_book"]["truth_status"] == "PRE_FIX_INFLATED_NEEDS_CLEAN_RESET"
    assert Decimal(by["live_edge_book"]["clean_return_pct"]) < 0
    assert by["max_profit_cherry_pick"]["truth_status"] == "BACKTEST_NOT_PROMOTABLE"
    assert any(i.startswith("HIGH_SHARPE_UNPROVEN") for i in by["max_profit_cherry_pick"]["flagged_issues"])
    assert r["truthful_count"] == 1 and r["flagged_count"] == 5
    assert r["live_order_capable"] is False and r["read_only"] is True
    assert r["snapshot_sha256"] == PBHA.compute_snapshot_sha256(r)
    assert r == PBHA.audit_all_strategy_truth(tmp_path)                  # deterministic
    json.dumps(r, allow_nan=False)


def test_auditor_mirrors_the_producer_thresholds():
    assert PBHA.HEDGED_CARRY_GLITCH_ABS_PCT == Decimal(str(hs.HEDGED_CARRY_MAX_ABS_DAILY_RET)) * 100
    assert PBHA.HEDGED_CARRY_SUSPECT_ABS_PCT == Decimal(str(hs.HEDGED_CARRY_SUSPECT_ABS_DAILY_RET)) * 100
    assert PBHA.BASE_EQUITY_DRIFT_DROP_PCT == FBU.BASE_EQUITY_DRIFT_MAX_DROP * 100
    assert PBHA.audit_all_strategy_truth(Path("does-not-exist-w53"))["books_total"] == 0
