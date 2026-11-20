import json

import numpy as np
import pandas as pd

from apex.fund import review as rv


def book(tmp_path, name, values, start="2026-11-05"):
    idx = pd.date_range(start, periods=len(values), freq="D")
    pd.Series(values, index=idx).to_frame("net").to_parquet(tmp_path / f"{name}_daily.parquet")


def row(rec, name):
    return next(r for r in rec["books"] if r["book"] == name)


def test_bars_come_from_the_existing_constants():
    from apex.fund import hl_shadow as hs, ledger, xyz_shadow as xs
    core = rv.registered_rule("hl_core")
    assert (core["weeks"], core["max_dd"], core["worst_day"], core["min_ann"]) == (12, hs.CORE_MAX_DD, hs.CORE_WORST_DAY, hs.CASH_HURDLE)
    assert core["source"].startswith("apex/fund/ledger.py") and ledger.REGISTRY["books"]["hl_core"]["rule"]["weeks"] == 12
    stack = rv.registered_rule("full_stack_max")
    assert (stack["weeks"], stack["max_dd"], stack["min_sharpe"]) == (xs.WEEKS["full_stack_max"], xs.DD_LIMIT["full_stack_max"], xs.MIN_SHARPE)
    assert rv.registered_rule("weekend_fade")["max_dd"] == xs.MAX_DD
    assert rv.registered_rule("multi_20")["max_dd"] == hs.TURBO_MAX_DD and rv.registered_rule("pm_core_b")["max_dd"] == hs.TURBO_MAX_DD
    assert rv.registered_rule("not_a_book") is None


def test_a_young_book_is_not_yet_and_figures_are_right(tmp_path):
    book(tmp_path, "hl_core", [0.001] * 28)
    rec = rv.review(tmp_path, "2026-12-18")
    r = row(rec, "hl_core")
    assert r["status"] == "NOT YET" and r["weeks_run"] == 4.0 and r["weeks_needed"] == 12
    assert abs(r["return"] - (1.001 ** 28 - 1)) < 1e-5 and r["max_dd"] == 0.0 and r["worst_day"] == 0.001


def test_a_breached_limit_fails_at_any_time(tmp_path):
    book(tmp_path, "hl_core", [0.001] * 10 + [-0.04] + [0.001] * 5)
    assert row(rv.review(tmp_path, "2026-12-18"), "hl_core")["status"] == "FAIL"           # a day under -3 %
    book(tmp_path, "full_stack_max", [0.01] * 5 + [-0.30] + [0.0] * 3)
    assert row(rv.review(tmp_path, "2026-12-18"), "full_stack_max")["status"] == "FAIL"    # a drawdown past 25 %


def test_at_the_registered_weeks_it_passes_or_fails_on_the_gain_tests(tmp_path):
    rng = np.random.default_rng(3)
    book(tmp_path, "full_stack_max", list(0.004 + rng.normal(0, 0.004, 26 * 7)))
    book(tmp_path, "weekend_fade", list(-0.0004 + rng.normal(0, 0.002, 26 * 7)))
    rec = rv.review(tmp_path, "2027-06-30")
    assert row(rec, "full_stack_max")["status"] == "PASS" and row(rec, "weekend_fade")["status"] == "FAIL"
    assert rec["counts"] == {"PASS": 1, "FAIL": 1}


def test_as_of_ignores_later_days_and_an_unknown_book_has_no_bar(tmp_path):
    book(tmp_path, "mystery", [0.001] * 60)
    r = row(rv.review(tmp_path, "2026-11-14"), "mystery")
    assert r["weeks_run"] == round(10 / 7, 1) and r["status"] == "NOT YET" and r["bar_source"] is None and "no registered bar" in r["bar"]


def test_carry_book_needs_52_weeks_and_t_of_two(tmp_path):
    book(tmp_path, "carry", [0.001] * 100)
    assert row(rv.review(tmp_path, "2027-03-01"), "carry")["status"] == "NOT YET"


def test_record_is_written_as_markdown_and_json_and_books_are_untouched(tmp_path):
    books, out = tmp_path / "b", tmp_path / "reports"
    books.mkdir()
    book(books, "hl_core", [0.001] * 28)
    before = (books / "hl_core_daily.parquet").read_bytes()
    assert rv.main(["--books", str(books), "--as-of", "2026-12-18", "--out", str(out)]) == 0
    md, js = out / "review_2026-12-18.md", out / "review_2026-12-18.json"
    assert "hl_core" in md.read_text() and "NOT YET" in md.read_text()
    assert json.loads(js.read_text())["books"][0]["book"] == "hl_core"
    assert (books / "hl_core_daily.parquet").read_bytes() == before and sorted(p.name for p in books.iterdir()) == ["hl_core_daily.parquet"]


def test_an_empty_folder_gives_an_empty_record(tmp_path):
    assert rv.review(tmp_path, "2026-12-18")["books"] == []
