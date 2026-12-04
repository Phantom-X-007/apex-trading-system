"""Wave 62 A18 (Pure Lane A): why the forward books stopped recording, and the fixes.

1. hl_shadow._run died on every tick from 2026-12-02 (KeyError: 'BTC'): W53 requires isCanonical spot tokens, the venue marks none of
   UBTC/UETH/USOL/HYPE/UZEC canonical, so every pair was refused and fixed_with_margin read a missing frame. The run now scores every book
   that reads no spot pair (binance_carry, trend, unlock, xs_ml_net), names the rest in summary["not_scored"], and leaves hl_core_targets
   untouched (the order runners keep holding on its old as_of).
2. A quarantined record restarts forward-only (rotation_calm): a rerun never re-simulates the quarantined span into the forward file.
3. The universal scorer reads ts_trend from hl_shadow/trend_daily.parquet (the producer's name, as the app and alloc_shadow read it),
   says why each missing book has no record, reports how far each real record lags the as-of day, and says when there is no state/ dir.
4. hl_status flags a run that skipped books, so a fresh "ran" cannot hide them.
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from apex import hl_status
from apex.fund import forward_books_universal_scorer as FBU
from apex.fund import hl_shadow as hs
from tests.test_hl_multi_forward import S as MULTI_S, live_panel
from tests.test_live_causality import CarryVenue, NOW_CARRY

H = pd.Timedelta(hours=1)


# ------------------------------------------------------------------------------------------------ hl_shadow: refused pairs never stop the run
def _hype_frame(days: pd.DatetimeIndex) -> pd.DataFrame:
    hype = pd.DataFrame({"spot": 30.0, "perp": 30.0, "usd": 1e8, "h": 31.0, "l": 29.0}, index=days)
    hype.attrs["funding"] = pd.Series(1e-5, index=pd.date_range(days[0], days[-1] + 23 * H, freq="h"))
    return hype


def _run_with_pairs(root: Path, monkeypatch, pairs: dict, refused: dict, now: pd.Timestamp = NOW_CARRY) -> dict:
    """hl_shadow.run on the synthetic venue of test_live_causality, with refresh_pairs returning `pairs` and reporting `refused`."""
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(root)
    venue = CarryVenue(now)
    days = pd.date_range("2026-06-01", venue.as_of, freq="D")
    seen = {}

    def fake_refresh_pairs(now_ms, fetch, root=None, *, require_canonical_spot=True, rejected=None):
        seen["require_canonical_spot"] = require_canonical_spot
        if rejected is not None:
            rejected.update(refused)
        return {k: (_hype_frame(days) if v is None else v) for k, v in pairs.items()}

    def fake_multi(d, carry_net, hype_net, state):
        seen["multi_hype_is_none"] = hype_net is None
        return {}

    monkeypatch.setattr(hs, "refresh_pairs", fake_refresh_pairs)
    monkeypatch.setattr(hs, "fixed_with_margin", lambda data, coins, **k: (pd.Series(1e-4, index=days), 0, {}))
    monkeypatch.setattr(hs, "rotation_book", lambda data, **k: (pd.Series(1e-4, index=days), 0, pd.DataFrame()))
    monkeypatch.setattr(hs, "score_multi", fake_multi)
    for name in ("score_pm", "score_stagger", "score_net_more", "score_net", "score_unlock", "score_ml", "funding_watch"):
        monkeypatch.setattr(hs, name, lambda *a, _n=name, **k: seen.setdefault("called", []).append(_n) or {})
    monkeypatch.setattr(hs, "record_borrow", lambda *a, **k: pd.Series(0.05, index=days))
    venue.seed_cache(root / hs.LIVE)
    out = hs.run(state=root / "shadow", now=venue.now, fetch=venue.fetch, get=venue.get)
    return {"out": out, "seen": seen, "state": root / "shadow"}


ALL_REFUSED = {c: f"U{c}: non-canonical wrapped spot token (Unit {c})" for c in ("BTC", "ETH", "SOL", "ZEC")}
ALL_REFUSED["HYPE"] = "HYPE: non-canonical wrapped spot token (Hyperliquid)"


def test_every_pair_refused_no_longer_kills_the_run_and_the_pair_free_books_keep_recording(tmp_path, monkeypatch):
    r = _run_with_pairs(tmp_path / "a", monkeypatch, pairs={}, refused=ALL_REFUSED)
    out, st = r["out"], r["state"]
    assert r["seen"]["require_canonical_spot"] is True                       # the W53 policy itself is untouched
    assert out["spot_pairs_refused"] == dict(sorted(ALL_REFUSED.items()))
    # the books that read no spot pair are scored and stored
    assert "binance_carry" in out and (st / "carry_daily.parquet").exists()
    assert {"score_unlock", "score_ml"} <= set(r["seen"]["called"])
    assert r["seen"]["multi_hype_is_none"] is True                            # trend is still written; the multi books are not
    # the books on the refused pairs are named, not silently dropped, and nothing is written for them
    ns = out["not_scored"]
    for name in ("floor_carry", "hype_carry", "rotation_calm", "hl_core", "core_turbo_20", "core_turbo_30", "hl_core_targets",
                 *hs.MULTI_BOOKS, "score_pm", "score_stagger", "score_net_more", "score_net", "funding_watch"):
        assert name in ns, name
    assert "BTC" in ns["floor_carry"] and "HYPE" in ns["hype_carry"] and "spot pair" in ns["rotation_calm"]
    for f in ("floor_carry_daily.parquet", "hype_carry_daily.parquet", "rotation_calm_daily.parquet", "hl_core_daily.parquet",
              "hl_core_targets.json"):
        assert not (st / f).exists(), f
    assert not {"score_pm", "score_stagger", "score_net_more", "score_net", "funding_watch"} & set(r["seen"]["called"])
    summary = json.loads((st / "summary.json").read_text(encoding="utf-8"))
    assert summary["not_scored"] == ns and summary["ran"]


def test_a_refused_core_coin_skips_only_the_books_built_on_it(tmp_path, monkeypatch):
    r = _run_with_pairs(tmp_path / "b", monkeypatch, pairs={"HYPE": None}, refused={"BTC": ALL_REFUSED["BTC"]})
    out, st = r["out"], r["state"]
    assert set(out["not_scored"]) == {"floor_carry"}
    assert out["hype_carry"] and out["hl_core"] and out["core_turbo_30"] and out["rotation_calm"]
    assert (st / "hl_core_targets.json").exists() and (st / "hype_carry_daily.parquet").exists()
    assert r["seen"]["multi_hype_is_none"] is False
    assert {"score_pm", "score_stagger", "score_net_more", "score_net", "funding_watch"} <= set(r["seen"]["called"])


def test_every_pair_priced_scores_everything_and_reports_an_empty_not_scored(tmp_path, monkeypatch):
    pairs = {c: None for c in ("BTC", "ETH", "SOL", "HYPE", "ZEC")}
    r = _run_with_pairs(tmp_path / "c", monkeypatch, pairs=pairs, refused={})
    assert r["out"]["not_scored"] == {}
    assert (r["state"] / "floor_carry_daily.parquet").exists() and (r["state"] / "hl_core_targets.json").exists()


# ------------------------------------------------------------------------------------------------ hl_shadow: forward-only restart
def test_pairs_not_priced_is_pure_and_names_the_missing_coins():
    assert hs.pairs_not_priced({"HYPE": 1}, ("HYPE",)) is None
    assert "BTC, ETH" in hs.pairs_not_priced({"HYPE": 1}, ("BTC", "ETH", "HYPE"))
    assert hs.pairs_not_priced({}, ()) is not None and hs.pairs_not_priced({"X": 1}, ()) is None


def test_forward_start_restarts_after_a_quarantine_and_the_registered_restart(tmp_path):
    assert hs.forward_start(tmp_path, "floor_carry") == hs.START
    assert hs.forward_start(tmp_path, "rotation_calm") == pd.Timestamp("2026-12-02")      # the canonical rule merged 2026-12-02
    (tmp_path / "hype_carry_daily.parquet.poisoned_2026-11-30").write_bytes(b"x")
    (tmp_path / "hype_carry_daily.parquet.poisoned_garbage").write_bytes(b"x")              # an unreadable marker is ignored
    assert hs.forward_start(tmp_path, "hype_carry") == pd.Timestamp("2026-12-01")
    (tmp_path / "rotation_calm_daily.parquet.poisoned_2026-12-05").write_bytes(b"x")
    assert hs.forward_start(tmp_path, "rotation_calm") == pd.Timestamp("2026-12-06")        # the later of the two wins


def test_a_quarantined_record_is_never_re_simulated_into_the_forward_file(tmp_path, monkeypatch):
    now = pd.Timestamp("2026-12-06 13:00")
    st = tmp_path / "q" / "shadow"
    st.mkdir(parents=True)
    (st / "rotation_calm_daily.parquet.poisoned_2026-11-30").write_bytes(b"quarantined")
    pairs = {c: None for c in ("BTC", "ETH", "SOL", "HYPE", "ZEC")}
    r = _run_with_pairs(tmp_path / "q", monkeypatch, pairs=pairs, refused={}, now=now)
    rot = pd.read_parquet(r["state"] / "rotation_calm_daily.parquet")
    assert rot.index.min() >= pd.Timestamp("2026-12-02") and len(rot)                     # only days after the restart
    floor = pd.read_parquet(r["state"] / "floor_carry_daily.parquet")
    assert floor.index.min() == hs.START                                                  # an unquarantined book is unchanged
    assert (st / "rotation_calm_daily.parquet.poisoned_2026-11-30").read_bytes() == b"quarantined"


def test_score_multi_without_the_hype_sleeve_writes_trend_and_no_multi_book(tmp_path):
    P, V, F = live_panel()
    i = P.index[P.index >= MULTI_S]
    out = hs.score_multi({"P": P, "V": V, "F": F}, pd.Series(0.0, index=i), None, tmp_path)
    assert out == {}
    assert (tmp_path / "trend_daily.parquet").exists() and (tmp_path / "trend_targets.json").exists()
    assert not any((tmp_path / f"{n}_daily.parquet").exists() for n in hs.MULTI_BOOKS)


# ------------------------------------------------------------------------------------------------ hl_status: skipped books are a problem
def _quiet_status(monkeypatch):
    monkeypatch.setattr(hl_status._runner_names, "STACK_RUNNERS", ())
    for name in ("fast_watch_lines", "step_lines", "pending_flag_lines", "evidence_lines", "heartbeat_lines", "delivery_lines", "clock_lines",
                 "mainnet_lines", "_adl_lines", "backup_lines"):
        monkeypatch.setattr(hl_status, name, lambda *a, **k: ([], []))


@pytest.mark.parametrize("skipped", [{}, {"hl_core": "spot pair not priced this run: HYPE"}])
def test_hl_status_names_books_a_fresh_run_skipped(tmp_path, monkeypatch, skipped):
    _quiet_status(monkeypatch)
    shadow = tmp_path / "fund" / "hl_shadow"
    shadow.mkdir(parents=True)
    (shadow / "summary.json").write_text(json.dumps({"ran": "2026-12-04T05:00:00", "start": "2026-11-05", "not_scored": skipped}), encoding="utf-8")
    _, bad = hl_status.check(shadow=shadow, exec_dir=tmp_path / "exec", tape=tmp_path / "tape", ledger=tmp_path / "ledger",
                             now=pd.Timestamp("2026-12-04 06:00:00"))
    assert not any("paper scoring is stale" in b for b in bad)
    hits = [b for b in bad if "paper scoring ran without" in b]
    assert bool(hits) is bool(skipped)
    if skipped:
        assert "hl_core" in hits[0] and "HYPE" in hits[0]


# ------------------------------------------------------------------------------------------------ the universal scorer
def _daily(path: Path, start: str, n: int, value: float = 0.001) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"net": [value * (1 if k % 2 else -0.5) for k in range(n)]},
                 index=pd.date_range(start, periods=n, freq="D")).to_parquet(path)


@pytest.fixture(scope="module")
def ledger_with_state(tmp_path_factory):
    root = tmp_path_factory.mktemp("w62state")
    st = root / "state"
    hl = st / "fund" / "hl_shadow"
    _daily(hl / "trend_daily.parquet", "2026-11-07", 24)                  # ts_trend, under the producer's name; last day 2026-11-30
    _daily(hl / "carry_daily.parquet", "2026-11-05", 26)                  # binance_carry, the existing alias
    (hl / "rotation_calm_daily.parquet.poisoned_2026-11-30").write_bytes(b"x")
    _daily(st / "fund" / "estate" / "bayes_band_daily.parquet", "2026-11-09", 25)   # last day 2026-12-03
    desk = st / "desk_books"
    desk.mkdir(parents=True)
    rows = [{"day": f"2026-11-{d}", "book": "whale_follow", "net": 0.001 * (d % 3 - 1), "equity": 1.0, "cost": 0.0, "funding": 0.0,
             "scored": d > 12} for d in range(12, 22)]
    rows += [{"day": "2026-11-21", "book": "fresh_fade", "net": 0.0, "equity": 1.0, "cost": 0.0, "funding": 0.0, "scored": False}]
    (desk / "journal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    ledger = FBU.build_forward_books_universal_ledger(state_dir=st, data_dir=root / "data", as_of_utc="2026-12-04T00:00:00Z")
    return ledger


def test_ts_trend_is_read_from_the_producers_trend_daily_file(ledger_with_state, tmp_path):
    row = ledger_with_state["books_by_name"]["ts_trend"]
    assert row["data_origin"] == FBU.ORIGIN_REAL_STATE and row["has_forward_record"] is True
    assert row["data_domains"] == ["state/fund/hl_shadow"] and row["scored_days_int"] == 24
    assert ledger_with_state["books_by_name"]["binance_carry"]["has_forward_record"] is True
    # the alias only names an existing producer file: a book with no file of its own is still missing
    pts = FBU.load_existing_state_ledger("ts_trend", tmp_path)
    assert pts is None


def test_missing_books_carry_a_reason_and_the_lists_reconcile(ledger_with_state):
    s = ledger_with_state["summary"]
    assert FBU.verify_forward_books_ledger(ledger_with_state) is True
    assert s["state_ledgers_found"] is True
    missing = s["missing_forward_record_books"]
    assert missing == sorted(r["book"] for r in ledger_with_state["books"] if not r["has_forward_record"])
    assert len(missing) == s["books_missing_forward_record"] and set(s["forward_gap_reasons"]) == set(missing)
    reasons = s["forward_gap_reasons"]
    assert "quarantined" in reasons["rotation_calm"] and "poisoned_2026-11-30" in reasons["rotation_calm"]
    assert "HL_EDGE.md section 70" in reasons["outcome_taker"]
    assert "combined paper fund" in reasons["xs_carry"] and "combined paper fund" in reasons["xs_mom"]
    assert "desk_books/journal.jsonl" in reasons["fresh_fade"]
    for name in ("ts_trend", "binance_carry", "bayes_band", "whale_follow"):
        assert name not in missing


def test_staleness_is_the_lag_of_the_newest_stored_day_behind_the_as_of_day(ledger_with_state):
    s, rows = ledger_with_state["summary"], ledger_with_state["books_by_name"]
    assert s["forward_lag_reference_day"] == "2026-12-04" and s["forward_stale_after_days"] == FBU.FORWARD_STALE_AFTER_DAYS == 3
    assert rows["bayes_band"]["forward_lag_days"] == 1 and rows["bayes_band"]["forward_record_stale"] is False
    assert rows["ts_trend"]["forward_lag_days"] == 4 and rows["ts_trend"]["forward_record_stale"] is True
    assert rows["whale_follow"]["forward_lag_days"] == 13 and rows["whale_follow"]["forward_record_stale"] is True
    assert {"ts_trend", "binance_carry", "whale_follow"} <= set(s["stale_forward_record_books"])
    assert "bayes_band" not in s["stale_forward_record_books"]
    assert s["stale_forward_record_count"] == len(s["stale_forward_record_books"])
    assert all("forward_lag_days" not in r for r in ledger_with_state["books"] if not r["has_forward_record"])


@pytest.mark.parametrize("mutate", [
    lambda s: s["stale_forward_record_books"].pop(),
    lambda s: s.__setitem__("stale_forward_record_count", s["stale_forward_record_count"] + 1),
    lambda s: s["missing_forward_record_books"].pop(),
    lambda s: s["forward_gap_reasons"].pop("xs_mom"),
    lambda s: s["forward_gap_reasons"].__setitem__("xs_mom", ""),
])
def test_the_verifier_refuses_resealed_lists_that_do_not_match_the_rows(ledger_with_state, mutate):
    tampered = json.loads(json.dumps(ledger_with_state))
    mutate(tampered["summary"])
    digest = FBU.compute_ledger_sha256(tampered)
    tampered["snapshot_sha256"] = tampered["content_sha256"] = digest
    assert FBU.verify_forward_books_ledger(tampered) is False


@pytest.mark.parametrize("make", [None, "empty_fund_dir"])
def test_a_state_dir_without_ledgers_is_named_as_the_reason_for_every_book(tmp_path, make):
    st = tmp_path / "no_state"
    if make == "empty_fund_dir":                                             # what a worktree is left with after some tests
        (st / "fund" / "hl_shadow").mkdir(parents=True)
    assert FBU.state_has_forward_ledgers(st) is False
    ledger = FBU.build_forward_books_universal_ledger(state_dir=st, data_dir=tmp_path / "data", as_of_utc="2026-12-04T00:00:00Z")
    s = ledger["summary"]
    assert FBU.verify_forward_books_ledger(ledger) is True
    assert s["state_ledgers_found"] is False and s["books_missing_forward_record"] == s["active_books_total"] == 86
    assert all("--state-dir" in v for v in s["forward_gap_reasons"].values())
    assert s["stale_forward_record_count"] == 0 and s["forward_lag_reference_day"] == "2026-12-04"


def test_the_dryrun_stage_reports_the_state_dir_the_gaps_and_the_staleness(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("w62_dryrun", Path(__file__).resolve().parents[1] / "scripts" / "run_all_desks_dryrun.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = Path(__file__).resolve().parents[1]
    st3 = mod._stage_3_forward_books_scorer(root, data_dir=tmp_path / "data", state_dir=tmp_path / "no_state", as_of_utc="2026-12-04T00:00:00Z")
    assert st3["passed"] is False and st3["metrics"]["state_ledgers_found"] is False
    assert "NO FORWARD LEDGERS" in st3["summary_line"] and "--state-dir" in st3["summary_line"]
    assert len(st3["metrics"]["missing_forward_record_books"]) == 86 and len(st3["forward_gap_reasons"]) == 86
