"""Wave 62 F4/F5/F8/F12/F13 (Pure Lane A): honest verdicts in the universal forward-book scorer.

F4  PROVEN_POSITIVE needs t >= 2 and Holm (1979) family-wise significance across the independent judged books, else POSITIVE_SO_FAR.
    The old point-estimate bar (28 d, Sharpe >= 0.5, DD <= 20 %) labelled about 45 % of zero-edge books PROVEN_POSITIVE.
F5  The per-book "causal prefix" was a SHA-256 of the recorded ledger: renamed ledger_digest_sha256 (old files still read); causal
    proofs are NOT_RUN for recorded books and run (template-scoped) only for proxy records the scorer itself generates.
F8  Beta to BTC, R^2 and the beta-hedged Sharpe next to the raw Sharpe.
F12 Books with a scheduled trading day (weekend_fade, weekend_nh: Mondays) meet the stale-zero guard on their scheduled days only.
F13 Identical return series are marked duplicate_of and counted once; the Holm family uses the independent count.
"""
from __future__ import annotations

import json
import random
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import List

import pandas as pd
import pytest

from apex.app import data as D
from apex.fund import forward_books_universal_scorer as FBU


def _spec(name: str) -> FBU.BookSpec:
    return next(s for s in FBU.discover_active_and_retired_books().active_books if s.name == name)


def _pts(rets: List[Decimal], start: date = date(2026, 11, 2)) -> List[FBU.DailyReturnPoint]:
    return [FBU.DailyReturnPoint(day=(start + timedelta(days=i)).isoformat(), raw_return=r) for i, r in enumerate(rets)]


def _write_daily(path: Path, start: str, rets: List[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"net": rets}, index=pd.date_range(start, periods=len(rets), freq="D")).to_parquet(path)


def _reseal(doc: dict) -> dict:
    digest = FBU.compute_ledger_sha256(doc)
    doc["snapshot_sha256"] = doc["content_sha256"] = digest
    return doc


# ------------------------------------------------------------------------------------------------ F4: Student t and Holm
@pytest.mark.parametrize("t,df,want", [(2.0, 10, 0.036694), (1.701131, 28, 0.05), (0.0, 5, 0.5), (-2.0, 10, 0.963306),
                                       (2.776445, 4, 0.025), (12.706205, 1, 0.025)])
def test_student_t_tail_matches_reference_values(t, df, want):
    assert FBU.student_t_sf(t, df) == pytest.approx(want, abs=2e-6)


def test_student_t_inverse_round_trips():
    for df in (3, 27, 60):
        for p in (0.05, 0.01, 0.001):
            assert FBU.student_t_sf(FBU.student_t_isf(p, df), df) == pytest.approx(p, rel=1e-6)


def test_holm_is_step_down_and_reports_the_corrected_threshold():
    cands = [("a", Decimal("6"), 40), ("b", Decimal("2.3"), 40), ("c", Decimal("2.2"), 40), ("d", Decimal("0.1"), 40)]
    out = FBU.holm_significance(cands)
    assert [out[k]["holm_rank"] for k in "abcd"] == [1, 2, 3, 4]
    assert out["a"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    # b at rank 2 is tested at 0.05 / 3: p(2.3, 39 df) ~ 0.0135 > 0.0167? no: 0.0135 <= 0.0167 -> rejected
    assert out["b"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    # c at rank 3 is tested at 0.05 / 2 = 0.025: p(2.2, 39) ~ 0.0169 -> rejected; d stops the procedure
    assert out["c"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    assert out["d"]["significance"] == FBU.SIGNIFICANCE_NOT_SIGNIFICANT
    assert out["a"]["holm_alpha_at_rank"] == "0.01250000" and out["d"]["holm_alpha_at_rank"] == "0.05000000"
    assert Decimal(out["a"]["corrected_t_threshold"]) > Decimal("2.3")          # t at p = 0.0125, 39 df ~ 2.33
    assert out["d"]["corrected_t_threshold"] == "2.0000"                         # t at p = 0.05 (1.68) is below the floor of 2
    # a single failure at rank 1 stops every later rejection, however strong
    out2 = FBU.holm_significance([("x", Decimal("1.0"), 40), ("y", Decimal("1.0"), 40)])
    assert {v["significance"] for v in out2.values()} == {FBU.SIGNIFICANCE_NOT_SIGNIFICANT}
    # the t >= 2 floor binds even when Holm rejects (one book, 400 days: p(1.9) < 0.05)
    assert FBU.holm_significance([("z", Decimal("1.9"), 400)])["z"]["significance"] == FBU.SIGNIFICANCE_NOT_SIGNIFICANT


def _null_rate(n_books: int, family: int, days: int, seed: int) -> tuple:
    """Zero-edge books (iid N(0, 1 %) daily): share labelled PROVEN_POSITIVE by the old point-estimate bar and by the new rule."""
    rng = random.Random(seed)
    old_pass = new_pass = any_family = 0
    spec = _spec("ts_trend")
    for start in range(0, n_books, family):
        recs, series = [], {}
        for j in range(family):
            rets = [Decimal(repr(round(rng.gauss(0.0, 0.01), 8))) for _ in range(days)]
            rec = FBU.score_single_book(spec, _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("sim",))
            old_pass += rec["point_estimate_bar_passed"]
            recs.append(rec)
            series[f"b{j}"] = (FBU.compute_t_stat(rets), days)
        holm = FBU.holm_significance([(k, t, n) for k, (t, n) in series.items()])
        hits = 0
        for j, rec in enumerate(recs):
            v = FBU._final_positive_verdict(rec["forward_verdict"], point_bar_passed=rec["point_estimate_bar_passed"],
                                            stale_zero=rec["stale_zero_feed_flagged"], significance=holm[f"b{j}"]["significance"])
            hits += v == FBU.VERDICT_PROVEN_POSITIVE
        new_pass += hits
        any_family += hits > 0
    return old_pass / n_books, new_pass / n_books, any_family / (n_books // family)


def test_simulation_zero_edge_books_are_proven_positive_at_most_about_5_percent():
    old_rate, new_rate, fwer = _null_rate(n_books=600, family=1, days=28, seed=62)
    assert old_rate > 0.35                       # the audit's finding: the point-estimate bar alone passes ~45 % of zero-edge books
    assert new_rate <= 0.05                      # one book alone: t >= 2 at 27 df is p ~ 0.028
    old_rate, new_rate, fwer = _null_rate(n_books=2400, family=12, days=30, seed=63)
    assert old_rate > 0.35
    assert new_rate <= 0.01                      # Holm across 12 books
    # chance of ANY false PROVEN_POSITIVE in a ledger of 12 books: Holm holds it at alpha = 0.05 (200 ledgers, sd ~0.015)
    assert fwer <= 0.08


def test_a_real_edge_still_proves_positive():
    rng = random.Random(7)
    rets = [Decimal(repr(round(0.004 + rng.gauss(0.0, 0.006), 8))) for _ in range(40)]
    rec = FBU.score_single_book(_spec("ts_trend"), _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("sim",))
    assert Decimal(rec["t_stat"]) > Decimal("3") and rec["forward_verdict"] == FBU.VERDICT_PROVEN_POSITIVE
    assert rec["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT and rec["t_stat_days"] == 40


# ------------------------------------------------------------------------------------------------ the ledger end to end
DAYS = 30
START = "2026-11-03"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("w62sig")
    st, data = root / "state", root / "data"
    hl = st / "fund" / "hl_shadow"
    rng = random.Random(11)
    btc_rets = [rng.gauss(0.0, 0.025) for _ in range(DAYS)]
    edge = [0.004 + rng.gauss(0.0, 0.004) for _ in range(DAYS)]
    weak = [0.0004 + rng.gauss(0.0, 0.01) for _ in range(DAYS)]                     # Sharpe ~0.8 point estimate, not significant
    while not (sum(weak) > 0 and 0.5 < (sum(weak) / DAYS) / (pd.Series(weak).std()) * 365 ** 0.5 < 6):
        weak = [0.0004 + rng.gauss(0.0, 0.01) for _ in range(DAYS)]
    _write_daily(hl / "pm_core_m_daily.parquet", START, edge)
    _write_daily(hl / "pm_core_n_daily.parquet", START, edge)                       # identical series: a duplicate, not a second book
    _write_daily(hl / "unlock_hl_daily.parquet", START, weak)
    _write_daily(hl / "hype_carry_daily.parquet", START, [0.5 * b + 0.0002 + rng.gauss(0.0, 0.002) for b in btc_rets])
    d0 = date.fromisoformat(START)
    mondays = [0.006 if (d0 + timedelta(days=i)).weekday() == 0 else 0.0 for i in range(DAYS)]
    _write_daily(hl / "weekend_fade_daily.parquet", START, mondays)
    _write_daily(hl / "weekend_nh_daily.parquet", START, mondays)
    _write_daily(hl / "night_fade_daily.parquet", START, [0.5 * r for r in mondays])  # same zeros, but no declared schedule
    # BTC benchmark: hourly closes whose daily closes give btc_rets on the book days
    closes, px = [], 90000.0
    day0 = pd.Timestamp(START) - pd.Timedelta(days=1)
    idx = pd.date_range(day0, periods=(DAYS + 1) * 24, freq="h")
    daily_close = [px]
    for r in btc_rets:
        daily_close.append(daily_close[-1] * (1 + r))
    for ts in idx:
        closes.append(daily_close[(ts.normalize() - day0).days])
    (data / "live_hl").mkdir(parents=True)
    pd.DataFrame({"time": idx, "close": closes, "volume": 1.0}).to_parquet(data / "live_hl" / "BTC_1h.parquet")
    ledger = FBU.build_forward_books_universal_ledger(state_dir=st, data_dir=data, as_of_utc="2026-12-03T00:00:00Z")
    return {"ledger": ledger, "btc": btc_rets, "root": root}


def test_ledger_verifies_and_reports_the_significance_fields(built):
    L = built["ledger"]
    assert FBU.verify_forward_books_ledger(L) is True
    s, rows = L["summary"], L["books_by_name"]
    mt = s["multiple_testing"]
    assert mt["method"] == FBU.MULTIPLE_TESTING_METHOD and mt["family_wise_alpha"] == "0.0500" and mt["min_t_stat"] == "2.0000"
    assert mt["judged_books"] == sorted(["hype_carry", "night_fade", "pm_core_m", "pm_core_n", "unlock_hl", "weekend_fade",
                                         "weekend_nh"])
    # pm_core_n and weekend_nh are duplicates: the family is the independent judged books
    assert mt["family_size"] == 5
    pm = rows["pm_core_m"]
    assert pm["forward_verdict"] == FBU.VERDICT_PROVEN_POSITIVE and pm["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    assert pm["t_stat_days"] == DAYS and Decimal(pm["t_stat"]) >= Decimal(pm["corrected_t_threshold"]) >= Decimal("2")
    assert pm["holm_family_size"] == 5
    weak = rows["unlock_hl"]
    assert weak["point_estimate_bar_passed"] is True                                # the old rule called it PROVEN_POSITIVE
    assert weak["forward_verdict"] == FBU.VERDICT_POSITIVE_SO_FAR and weak["significance"] == FBU.SIGNIFICANCE_NOT_SIGNIFICANT
    assert s["verdict_counts"][FBU.VERDICT_POSITIVE_SO_FAR] >= 1
    # books outside the judged set carry no test
    assert rows["ts_trend"]["significance"] == FBU.SIGNIFICANCE_NOT_JUDGED and "holm_rank" not in rows["ts_trend"]


def test_duplicates_are_marked_counted_once_and_inherit_the_test(built):
    s, rows = built["ledger"]["summary"], built["ledger"]["books_by_name"]
    assert s["duplicate_books"] == {"pm_core_n": "pm_core_m", "weekend_nh": "weekend_fade"}
    assert s["duplicate_groups"] == {"pm_core_m": ["pm_core_n"], "weekend_fade": ["weekend_nh"]}
    assert rows["pm_core_n"]["duplicate_of"] == "pm_core_m" and rows["pm_core_m"]["duplicate_of"] == ""
    assert rows["pm_core_n"]["significance_inherited_from"] == "pm_core_m"
    assert rows["pm_core_n"]["forward_verdict"] == rows["pm_core_m"]["forward_verdict"]
    assert s["independent_books"] == 5 == len(s["independent_book_names"])
    assert "pm_core_n" not in s["independent_book_names"] and "weekend_nh" not in s["independent_book_names"]


def test_scheduled_books_meet_the_stale_zero_guard_on_their_scheduled_days_only(built):
    rows = built["ledger"]["books_by_name"]
    wf = rows["weekend_fade"]
    assert wf["trading_schedule"] == "WEEKLY_MONDAY_CLOSE" and wf["stale_zero_basis"] == "SCHEDULED_DAYS_ONLY"
    assert wf["stale_zero_feed_flagged"] is False and wf["truth_flag"] == FBU.TRUTH_FLAG_CLEAN
    assert wf["scheduled_days"] == sum(1 for i in range(DAYS) if (date.fromisoformat(START) + timedelta(days=i)).weekday() == 0)
    # the same record on a book with no declared schedule is still flat
    assert rows["night_fade"]["stale_zero_feed_flagged"] is True and rows["night_fade"]["stale_zero_basis"] == "ALL_DAYS"


def test_a_scheduled_book_whose_scheduled_days_are_zero_is_still_flagged():
    rets = [Decimal("0")] * 42                                                     # six Mondays at zero
    rec = FBU.score_single_book(_spec("weekend_fade"), _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("sim",))
    assert rec["stale_zero_feed_flagged"] is True and rec["trading_schedule"] == "WEEKLY_MONDAY_CLOSE"
    on_mon = [Decimal("0.003") if (date(2026, 11, 2) + timedelta(days=i)).weekday() == 0 else Decimal("0") for i in range(42)]
    assert FBU.score_single_book(_spec("weekend_fade"), _pts(on_mon), data_origin=FBU.ORIGIN_REAL_STATE,
                                 data_domains=("sim",))["stale_zero_feed_flagged"] is False


def test_beta_to_btc_and_the_beta_hedged_sharpe(built):
    L = built["ledger"]
    s, rows = L["summary"], L["books_by_name"]
    assert s["btc_benchmark_source"] == "data/live_hl/BTC_1h.parquet" and s["btc_benchmark_days"] == DAYS
    hc = rows["hype_carry"]
    assert hc["beta_hedge_status"] == FBU.BETA_STATUS_OK and hc["btc_overlap_days"] == DAYS
    assert Decimal("0.45") < Decimal(hc["btc_beta"]) < Decimal("0.55")
    assert Decimal(hc["btc_r_squared"]) > Decimal("0.9")
    assert hc["raw_sharpe_on_btc_overlap"] == hc["net_sharpe_est"]
    # hedging out a 0.5 BTC beta leaves the small drift over a much smaller residual: the hedged Sharpe is not the raw one
    assert hc["beta_hedged_sharpe_est"] != hc["net_sharpe_est"]


def test_beta_is_unavailable_without_btc_data_and_needs_overlap():
    pts = _pts([Decimal("0.001")] * 20)
    assert FBU.beta_hedged_stats(pts, {})["beta_hedge_status"] == FBU.BETA_STATUS_NO_BTC
    few = {p.day: Decimal("0.01") * (i % 3 - 1) for i, p in enumerate(pts[:5])}
    assert FBU.beta_hedged_stats(pts, few)["beta_hedge_status"] == FBU.BETA_STATUS_SHORT
    flat = {p.day: Decimal("0.01") for p in pts}
    assert FBU.beta_hedged_stats(pts, flat)["beta_hedge_status"] == FBU.BETA_STATUS_FLAT_BTC


def test_btc_returns_are_computed_only_for_the_requested_days(tmp_path):
    data = tmp_path / "data"
    (data / "live_hl").mkdir(parents=True)
    idx = pd.date_range("2026-11-01", periods=10 * 24, freq="h")
    pd.DataFrame({"time": idx, "close": [100.0 + (ts.day - 1) for ts in idx]}).to_parquet(data / "live_hl" / "BTC_1h.parquet")
    out, src = FBU.load_btc_daily_returns(data, {"2026-11-05", "2026-11-06", "2026-11-30"})
    assert src == "data/live_hl/BTC_1h.parquet" and sorted(out) == ["2026-11-05", "2026-11-06"]
    assert out["2026-11-05"].quantize(Decimal("1e-12")) == (Decimal(1) / Decimal(103)).quantize(Decimal("1e-12"))


# ------------------------------------------------------------------------------------------------ F5: digests are not proofs
def test_ledger_digest_is_named_as_a_digest_and_proofs_are_not_run_for_recorded_books(built):
    L = built["ledger"]
    s, rows = L["summary"], L["books_by_name"]
    assert "all_causal_prefixes_present" not in s and "all_causal_proofs_passed" not in s
    assert s["all_ledger_digests_present"] is True and s["causal_proofs"] == FBU.CAUSAL_PROOF_NOT_RUN
    for r in L["books"]:
        assert "causal_prefix_sha256" not in r and len(r["ledger_digest_sha256"]) == 64
        if r["has_forward_record"]:
            assert r["causal_proof"] == FBU.CAUSAL_PROOF_NOT_RUN and "no lookahead-invariance hook" in r["causal_proof_note"]
        else:                                     # proxy records: the template that produced them is proven, scoped to the proxy
            assert r["causal_proof"] == FBU.CAUSAL_PROOF_TEMPLATE_PASSED and "not the book's own code" in r["causal_proof_note"]
    tp = s["template_proxy_causal_proofs"]
    assert tp["run"] == tp["passed"] == s["books_missing_forward_record"] and tp["failed"] == 0
    assert s["causal_proof_counts"][FBU.CAUSAL_PROOF_NOT_RUN] == s["books_with_live_forward_record"]


def test_proxy_proofs_can_be_skipped_and_then_say_not_run(tmp_path):
    L = FBU.build_forward_books_universal_ledger(state_dir=tmp_path / "s", data_dir=tmp_path / "d", as_of_utc="2026-12-03T00:00:00Z",
                                                 run_proxy_causal_proofs=False)
    assert FBU.verify_forward_books_ledger(L) is True
    assert L["summary"]["causal_proof_counts"] == {FBU.CAUSAL_PROOF_NOT_RUN: 86, FBU.CAUSAL_PROOF_TEMPLATE_FAILED: 0,
                                                   FBU.CAUSAL_PROOF_TEMPLATE_PASSED: 0}


def _legacy(doc: dict) -> dict:
    """A ledger as a pre-W62 build wrote it: causal_* names, none of the W62 fields."""
    old = json.loads(json.dumps(doc))
    w62_row = ("ledger_digest_sha256", "ledger_digest_cutoff_day", "causal_proof", "causal_proof_note", "causal_proof_cutoff_day",
               "point_estimate_bar_passed", "t_stat", "t_stat_days", "min_t_stat", "significance_judged", "significance",
               "p_value_one_sided", "holm_rank", "holm_family_size", "holm_alpha_at_rank", "corrected_t_threshold",
               "significance_inherited_from", "duplicate_of")
    for r in old["books"]:
        r["causal_prefix_sha256"] = r["ledger_digest_sha256"]
        r["causal_cutoff_day"] = r["ledger_digest_cutoff_day"]
        if r["forward_verdict"] == FBU.VERDICT_POSITIVE_SO_FAR:
            r["forward_verdict"] = FBU.VERDICT_PROVEN_POSITIVE
        for k in w62_row:
            r.pop(k, None)
    old["books_by_name"] = {r["book"]: r for r in old["books"]}
    s = old["summary"]
    s["all_causal_prefixes_present"] = s.pop("all_ledger_digests_present")
    for k in ("causal_proofs", "causal_proofs_note", "causal_proof_counts", "template_proxy_causal_proofs", "multiple_testing",
              "independent_books", "independent_book_names", "duplicate_books", "duplicate_groups"):
        s.pop(k)
    return _reseal(old)


def test_pre_w62_ledger_files_still_verify_and_read_honestly(built, tmp_path):
    old = _legacy(built["ledger"])
    assert FBU.verify_forward_books_ledger(old) is True
    st = tmp_path / "state"
    st.mkdir()
    (st / "forward_books_universal_ledger.json").write_text(json.dumps(old), encoding="utf-8")
    snap = D.forward_books_universal_ledger_snapshot(st)
    assert snap["available"] is True and snap["status"] == "verified"
    assert snap["all_ledger_digests_present"] is True                  # the old key read as what it was: a digest
    assert snap["causal_proofs"] == "NOT_RUN"                          # never upgraded to a proof
    assert "all_causal_prefixes_present" not in snap and snap["independent_books"] is None


def test_the_app_payload_carries_the_judged_books(built, tmp_path):
    st = tmp_path / "state"
    FBU.write_forward_books_ledger(built["ledger"], st / "forward_books_universal_ledger.json")
    snap = D.forward_books_universal_ledger_snapshot(st)
    assert snap["status"] == "verified" and snap["causal_proofs"] == "NOT_RUN" and snap["independent_books"] == 5
    assert snap["multiple_testing_method"] == FBU.MULTIPLE_TESTING_METHOD and snap["multiple_testing_family_size"] == 5
    assert snap["duplicate_books"] == {"pm_core_n": "pm_core_m", "weekend_nh": "weekend_fade"}
    jb = {r["book"]: r for r in snap["judged_books"]}
    assert jb["unlock_hl"]["forward_verdict"] == "POSITIVE_SO_FAR" and jb["pm_core_m"]["significance"] == "SIGNIFICANT"
    assert jb["pm_core_m"]["t_stat_days"] == DAYS and Decimal(jb["pm_core_m"]["corrected_t_threshold"]) >= 2
    assert jb["hype_carry"]["btc_beta"] != "0.0000"


@pytest.mark.parametrize("mutate", [
    lambda L: L["books_by_name"]["unlock_hl"].__setitem__("forward_verdict", FBU.VERDICT_PROVEN_POSITIVE),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("significance", FBU.SIGNIFICANCE_NOT_SIGNIFICANT),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("t_stat", "1.9000"),
    lambda L: L["summary"].__setitem__("causal_proofs", "ALL_PASSED"),
    lambda L: L["summary"].__setitem__("all_causal_proofs_passed", True),
    lambda L: L["summary"]["multiple_testing"].__setitem__("family_size", 7),
    lambda L: L["summary"].__setitem__("independent_books", 7),
    lambda L: L["books_by_name"]["pm_core_n"].__setitem__("duplicate_of", ""),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("causal_proof", FBU.CAUSAL_PROOF_TEMPLATE_PASSED),
    lambda L: L["summary"]["verdict_counts"].__setitem__(FBU.VERDICT_PROVEN_POSITIVE, 9),
    # W66 (audit N-009): the always-valid bar is recomputed by the verifier, never trusted from the file
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("sequential_t_threshold", "2.0000"),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("corrected_t_threshold", "2.0000"),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("t_stat", "2.5000"),
    lambda L: L["books_by_name"]["pm_core_m"].__setitem__("holm_family_size", 1),
    lambda L: [L["books_by_name"]["pm_core_m"].pop(k) for k in ("sequential_t_threshold", "sequential_method")],
    lambda L: L["summary"]["multiple_testing"].__setitem__("method", "HOLM_1979_ONE_SIDED_T"),
    lambda L: L["summary"]["multiple_testing"].__setitem__("sequential_mixture_rho", "1.0000"),
])
def test_the_verifier_refuses_resealed_tampering_with_the_w62_fields(built, mutate):
    L = json.loads(json.dumps(built["ledger"]))
    mutate(L)
    L["books"] = [L["books_by_name"][r["book"]] for r in L["books"]]
    assert FBU.verify_forward_books_ledger(_reseal(L)) is False
