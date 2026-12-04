"""W62 F6 (Pure Lane A): sealed holdouts are DATE windows of datasets, and every reader goes through apex/holdout_guard.py.

1. The registry: every window has its data folders, inclusive dates and a source; ambiguous windows are listed, never enforced.
2. guard_frame / assert_no_holdout_rows refuse sealed rows unless an open_once record names that purpose AND window; clip_to_development
   is what a non-study reader does instead.
3. open_once(..., windows=...) records the windows; omitted, the record is exactly as before.
4. master_fund_ab_v2_upgrade no longer reads hl/d1 or funding inside a sealed window; max_profit_cherry_pick_allocator no longer reads
   data/lab/y2026 and clips hl/xyz and hl/d1.
5. A scan of apex/: a module that names y2026, data/hl/d1 or data/hl/xyz without importing apex.holdout_guard fails unless it is in
   exactly one documented allowlist (not a reader, forward/live by design, or remaining), and each allowlist equals its section of
   docs/pending/W62_HOLDOUT_GUARD_REMAINING.md (W63).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import holdout_guard as HG
from apex.validation import holdout as ho

ROOT = Path(__file__).resolve().parents[1]
APEX = ROOT / "apex"
REMAINING_DOC = ROOT / "docs" / "pending" / "W62_HOLDOUT_GUARD_REMAINING.md"

# The allowlists mirror docs/pending/W62_HOLDOUT_GUARD_REMAINING.md section by section: each section opens with
# `<!-- allowlist: NAME -->` and its table rows start with the module path. A module that names y2026, data/hl/d1 or data/hl/xyz without
# importing apex.holdout_guard must sit in exactly one of them, with its reason.

# Names a sealed folder but reads no sealed row: prose, a forbidden name, coin or file NAMES of the folder, its universe.json metadata.
NOT_A_READER = {
    "apex/app_stance_auditor.py": "prose",
    "apex/idea_generator_guard.py": "prose and signature tokens",
    "apex/research_jobs.py": "job comment (protected file)",
    "apex/sessions/s3_selection.py": "FORBIDDEN_PERIODS",
    "apex/cost_rejected_maker_reread.py": "refuses y2026 by name",
    "apex/sweep_14c_closure_engine.py": "refuses y2026 by name",
    "apex/bayes_fresh2.py": "coin names of the folder only",
    "apex/fund/lake_full_utilization_suite.py": "FORBIDDEN_PATH_PARTS; hl/d1 file names only; every read cut at 2024-12-31",
    "apex/data_contracts.py": "data contract row",
    "apex/futures_delist.py": "hl/d1 file names only",
    "apex/strategies/hl_mm/fees.py": "docstring",
    "apex/strategies/hl_mm/data.py": "growth-mode flags from hl/xyz/universe.json",
    "apex/holiday_calendars_global.py": "docstring and a list verified against universe.json",
    "apex/xyz_mm.py": "growth-mode names from hl/xyz/universe.json",
    "apex/detective_file_h1_h16_engine.py": "presence check of the folder",
}

# Forward or live by design: reads the recent rows of a sealed folder as the input of a forward book or a data pipeline, never to score
# a registered holdout.
FORWARD_BY_DESIGN = {
    "apex/fund/live_edge_paper_trader.py": "forward paper book on today's closed daily bars",
    "apex/fund/live_paper_marathon_runner.py": "forward paper marathon; default backfill 60 days before as_of",
    "apex/data/events.py": "data pipeline: the xyz names and a same-company check of the perp closes before a stock file is kept",
    "apex/xyz_orb.py": "scored forward only; xyz funding for the sessions it scores",
}

# Not yet behind the guard: modules that read y2026 rows (owner decision per registration).
Y2026_REMAINING = {
    # registered holdout readers with their own refusing opening guard
    "apex/buy_the_breakers.py": "own open_once",
    "apex/cap_study.py": "own open_once",
    "apex/carry_sameday_and_glide_study.py": "own opened marker",
    "apex/shock_cross.py": "own opened marker",
    "apex/vol_band_matched.py": "own open_once",
    # studies reading y2026 as their held period without a record
    "apex/band_sizing.py": "unguarded study",
    "apex/bayes_band_audit.py": "unguarded study",
    "apex/bayes_v2.py": "unguarded study",
    "apex/bot_rules.py": "unguarded study",
    "apex/cascade_fade.py": "unguarded study",
    "apex/chassis_lab.py": "unguarded study",
    "apex/hour_season.py": "unguarded study",
    "apex/lead_lag.py": "unguarded study",
    "apex/lead_lag_maker_study.py": "unguarded study",
    "apex/meta_alloc.py": "unguarded study",
    "apex/oi_div.py": "unguarded study",
    "apex/pairs_arb.py": "unguarded study",
    "apex/regime_gate.py": "unguarded study",
    "apex/round_numbers_maker_study.py": "unguarded study",
    "apex/sessions/session_desk.py": "caller-supplied y2026 bars",
    "apex/strat_lab.py": "shared WARM loader",
    "apex/stress_committee.py": "unguarded study",
    "apex/throne_lab.py": "unguarded study",
    "apex/trend_spread.py": "unguarded study",
    "apex/vol_band.py": "unguarded study",
}

# Not yet behind the guard: modules that read hl/d1 or hl/xyz rows inside a sealed window (owner decision per module).
HL_REMAINING = {
    "apex/bayes_nonc.py": "cluster 233 scores xyz 2026-01-01..2026-11-07",
    "apex/cap_study.py": "own open_once",
    "apex/carry_sameday_and_glide_study.py": "own opened marker",
    "apex/crypto_book_binance_rerank.py": "pending registration, panel through 2026-09-30",
    "apex/fade_cross_only.py": "registered fade study through hl_xyz.load",
    "apex/fund/apex_grand_combined_main_stack.py": "multi-year stack",
    "apex/fund/forward_books_universal_scorer.py": "proxy panels reach sealed rows",
    "apex/fund/market_regime_specialist_matrix.py": "multi-year panel from 2024-01-01",
    "apex/fund/omni_market_unified_stack.py": "multi-year stack",
    "apex/fund/unified_real_tape_stack.py": "multi-year stack",
    "apex/hl_angles.py": "HL cluster study",
    "apex/hl_cross.py": "HL cluster study",
    "apex/hl_search3.py": "HL cluster study, no record",
    "apex/master_fund_compound_study.py": "OOS span overlaps three windows",
    "apex/max_profit_verticals_engine.py": "Wave 35-B study to now",
    "apex/sessions/session_desk.py": "xyz sessions",
    "apex/shizu_plus_alpha_lab.py": "dev window to 2026-08-31",
    "apex/strategies/builder_markets_super_engine.py": "offline engine, full history",
    "apex/strategies/hlp_liquidation_oi_flow_alpha.py": "offline engine, full history",
    "apex/strategies/l2_depth_maker_mm_super_engine.py": "offline engine, full history",
    "apex/strategies/meme_listing_unlock_alpha.py": "offline engine, full history",
    "apex/strategies/onchain_defi_vrp_events_engine.py": "offline engine, full history",
}

# Converted (W62 F6 and W63): behind apex.holdout_guard, never allowlisted again.
CONVERTED = (
    "apex/fund/master_fund_ab_v2_upgrade.py", "apex/max_profit_cherry_pick_allocator.py",
    "apex/features/frontier_feature_store.py", "apex/hl_tradable_kalman_statarb.py", "apex/p14_hl_maker_residual_book.py",
    "apex/p02_intraday_1h_grid_lab.py", "apex/coupled_alpha_discovery_lab.py", "apex/p05_unified_event_book.py", "apex/hl_xyz.py",
)
ALLOWLISTS = {"NOT_A_READER": NOT_A_READER, "FORWARD_BY_DESIGN": FORWARD_BY_DESIGN, "Y2026_REMAINING": Y2026_REMAINING,
              "HL_REMAINING": HL_REMAINING}

_IMPORTS_GUARD = re.compile(r"^\s*(from apex import holdout_guard|import apex\.holdout_guard|from apex\.holdout_guard import|"
                            r"from \.+ import holdout_guard|from \.+holdout_guard import)", re.M)
_HL_SEALED_FOLDER = re.compile(r"""hl/(?:d1|xyz)\b|["']hl["']\s*(?:/|,)\s*["'](?:d1|xyz)["']""")


def _names_y2026(text: str) -> bool:
    return "y2026" in text


def _names_hl_folder(text: str) -> bool:
    return bool(_HL_SEALED_FOLDER.search(text))


def _modules(pred) -> dict:
    out = {}
    for p in sorted(APEX.rglob("*.py")):
        if "__pycache__" in p.parts or p.name == "holdout_guard.py":
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if pred(text):
            out[p.relative_to(ROOT).as_posix()] = text
    return out


def _y2026_modules() -> dict:
    return _modules(_names_y2026)


def _hl_folder_modules() -> dict:
    return _modules(_names_hl_folder)


def _unguarded(mods: dict, *allow: dict) -> list:
    return sorted(k for k, t in mods.items() if not _IMPORTS_GUARD.search(t) and not any(k in a for a in allow))


def _doc_sections() -> dict:
    doc = REMAINING_DOC.read_text(encoding="utf-8")
    parts = re.split(r"<!-- allowlist: ([A-Z0-9_]+) -->", doc)
    return {parts[i]: set(re.findall(r"^\| `(apex/[^`]+\.py)`", parts[i + 1], re.M)) for i in range(1, len(parts) - 1, 2)}


# ------------------------------------------------------------------------------------------------ 5. the scan
def test_every_y2026_reader_is_guarded_or_documented():
    unguarded = _unguarded(_y2026_modules(), Y2026_REMAINING, NOT_A_READER, FORWARD_BY_DESIGN)
    assert unguarded == [], (f"modules name y2026 without apex.holdout_guard and are not documented: {unguarded}. Wrap the read with "
                             "holdout_guard.guard_frame / guard_read / clip_to_development, or document it in "
                             "docs/pending/W62_HOLDOUT_GUARD_REMAINING.md and the matching allowlist")


def test_every_hl_d1_or_xyz_reader_is_guarded_or_documented():
    unguarded = _unguarded(_hl_folder_modules(), HL_REMAINING, NOT_A_READER, FORWARD_BY_DESIGN)
    assert unguarded == [], (f"modules name data/hl/d1 or data/hl/xyz (sealed windows) without apex.holdout_guard: {unguarded}. "
                             "Clip with holdout_guard.clip_to_development / guard_read, or document them in "
                             "docs/pending/W62_HOLDOUT_GUARD_REMAINING.md and the matching allowlist")


def test_a_new_unguarded_reader_still_fails_the_scan():
    new = {"apex/new_study.py": 'P = pd.read_parquet(Path("data/hl/d1") / "BTC.parquet")\n',
           "apex/new_lab.py": 'P = strat_lab.load(Path("data/lab/y2026"))\n',
           "apex/new_guarded.py": 'from apex import holdout_guard as HG\nP = HG.guard_read(pd.read_parquet("data/hl/xyz/d1/x.parquet"), "n", "x")\n'}
    hl = {k: t for k, t in new.items() if _names_hl_folder(t)}
    y26 = {k: t for k, t in new.items() if _names_y2026(t)}
    assert _unguarded(hl, HL_REMAINING, NOT_A_READER, FORWARD_BY_DESIGN) == ["apex/new_study.py"]
    assert _unguarded(y26, Y2026_REMAINING, NOT_A_READER, FORWARD_BY_DESIGN) == ["apex/new_lab.py"]


def test_the_allowlists_have_no_stale_entries():
    y26, hl = _y2026_modules(), _hl_folder_modules()
    assert sorted(k for k in Y2026_REMAINING if k not in y26 or _IMPORTS_GUARD.search(y26[k])) == []
    assert sorted(k for k in HL_REMAINING if k not in hl or _IMPORTS_GUARD.search(hl[k])) == []
    for name in ("NOT_A_READER", "FORWARD_BY_DESIGN"):
        stale = sorted(k for k in ALLOWLISTS[name] if (k not in y26 and k not in hl) or _IMPORTS_GUARD.search((ROOT / k).read_text(
            encoding="utf-8")))
        assert stale == [], f"{name}: no longer names a sealed folder, or now behind the guard - drop it: {stale}"
    # a module is classified once: not-a-reader and forward-by-design exclude every other list
    for a in ("NOT_A_READER", "FORWARD_BY_DESIGN"):
        for b, other in ALLOWLISTS.items():
            if a != b:
                assert not set(ALLOWLISTS[a]) & set(other), (a, b)
    assert not set(CONVERTED) & set().union(*ALLOWLISTS.values())
    for k in CONVERTED:
        assert _IMPORTS_GUARD.search((ROOT / k).read_text(encoding="utf-8")), k


def test_the_allowlists_match_the_doc_exactly():
    sections = _doc_sections()
    assert set(ALLOWLISTS) <= set(sections), sorted(set(ALLOWLISTS) - set(sections))
    for name, allow in ALLOWLISTS.items():
        assert sections[name] == set(allow), (name, sorted(sections[name] ^ set(allow)))
    converted = sections.get("CONVERTED", set())
    assert converted == set(CONVERTED), sorted(converted ^ set(CONVERTED))


def test_the_doc_counts_are_the_allowlists():
    doc = REMAINING_DOC.read_text(encoding="utf-8")
    y26, hl = _y2026_modules(), _hl_folder_modules()
    rem = set(Y2026_REMAINING) | set(HL_REMAINING)
    assert f"**{len(Y2026_REMAINING)}** y2026 modules and **{len(HL_REMAINING)}** hl/d1-or-hl/xyz modules remain" in doc
    assert f"(**{len(Y2026_REMAINING) + len(HL_REMAINING)}** rows, **{len(rem)}** distinct files)" in doc
    assert f"**{len(NOT_A_READER)}** modules read no sealed row" in doc
    assert f"**{len(FORWARD_BY_DESIGN)}** are forward or live by design" in doc
    assert f"**{len(CONVERTED)}** modules are behind the guard" in doc
    assert all(k in y26 or k in hl for k in CONVERTED)


def test_the_hl_folder_pattern_matches_both_spellings():
    for s in ('root / "hl" / "d1" / f"{c}.parquet"', "Path('data/hl/xyz/d1')", 'os.path.join(d, "hl", "d1")'):
        assert _HL_SEALED_FOLDER.search(s), s
    for s in ('"hl/d1x"', '"hl" / "h1"', "hl_d1", '"hl/xyzzy"'):
        assert not _HL_SEALED_FOLDER.search(s), s


def test_the_two_named_modules_are_behind_the_guard():
    mods = _y2026_modules()
    for k in ("apex/fund/master_fund_ab_v2_upgrade.py", "apex/max_profit_cherry_pick_allocator.py"):
        assert _IMPORTS_GUARD.search((ROOT / k).read_text(encoding="utf-8")), k
        assert k not in Y2026_REMAINING and k not in NOT_A_READER
    alloc = (ROOT / "apex/max_profit_cherry_pick_allocator.py").read_text(encoding="utf-8")
    assert '/ "y2026"' not in alloc and "lab_y2026" not in alloc               # the folder is not read any more
    assert "apex/max_profit_cherry_pick_allocator.py" in mods                     # only its comment names it


# ------------------------------------------------------------------------------------------------ 1. registry
def test_the_registry_is_complete_and_cited():
    ids = [w.window_id for w in HG.SEALED_WINDOWS]
    assert len(ids) == len(set(ids)) == 4
    assert set(ids) == {"lab_y2026", "hl_native_holdout", "binance_858_holdout", "xyz_holdout"}
    for w in HG.SEALED_WINDOWS:
        assert w.datasets and all(not d.startswith(("/", "data/")) for d in w.datasets)
        pd.Timestamp(w.start)
        assert w.end is None or pd.Timestamp(w.end) >= pd.Timestamp(w.start)
        assert len(w.source) > 30
    assert {a["window"].split()[0] for a in HG.AMBIGUOUS_WINDOWS} == {"frontier", "hl_native_holdout"}
    assert [h["holdout"].split()[:2] for h in HG.REGISTRATION_SCOPED_HOLDOUTS] == [["HL_EDGE", "141"]]   # settled by its registration
    assert all(a["source"] and a["why"] for a in HG.AMBIGUOUS_WINDOWS)
    assert set(HG.LEGACY_RECORD_WINDOWS) <= {r for r in ("buy_the_breakers",)}
    doc = REMAINING_DOC.read_text(encoding="utf-8")
    for w in HG.SEALED_WINDOWS:
        assert f"`{w.window_id}`" in doc


@pytest.mark.parametrize("dataset,want", [
    ("lab/y2026/BTC.parquet", ("lab_y2026",)),
    ("data/lab/y2026_ext/ETH.parquet", ("lab_y2026",)),
    ("C:/Users/x/apex/data/hl/d1/BTC.parquet", ("hl_native_holdout",)),
    ("funding/hyperliquid_BTC.parquet", ("hl_native_holdout",)),
    ("funding/binance_BTCUSDT.parquet", ("binance_858_holdout",)),
    ("universe/BTCUSDT.parquet", ("binance_858_holdout",)),
    ("hl/xyz/d1/xyz_TSLA.parquet", ("xyz_holdout",)),
    ("lab/build/BTC.parquet", ()),
    ("live_hl/BTC_1h.parquet", ()),
    ("hl/d1x/BTC.parquet", ()),
    ("funding/okx_BTC.parquet", ()),
])
def test_windows_follow_the_dataset_path(dataset, want):
    assert tuple(w.window_id for w in HG.windows_for(dataset)) == want


# ------------------------------------------------------------------------------------------------ 2. guard and clip
def _frame(start: str, n: int, freq: str = "D", tz=None) -> pd.DataFrame:
    return pd.DataFrame({"c": np.arange(n, dtype=float) + 1.0}, index=pd.date_range(start, periods=n, freq=freq, tz=tz))


def test_rows_inside_a_window_are_refused_without_a_record(tmp_path):
    df = _frame("2025-06-25", 12)
    rec = tmp_path / "holdout_openings.jsonl"
    assert HG.holdout_rows(df.index, dataset="hl/d1/BTC.parquet") == {"hl_native_holdout": 6}
    with pytest.raises(HG.HoldoutGuardError, match="hl_native_holdout"):
        HG.guard_frame(df, "some_allocator", dataset="hl/d1/BTC.parquet", records=rec)
    # the same rows from an unsealed folder, or rows before the window, pass
    assert HG.guard_frame(df, "x", dataset="live_hl/BTC_1h.parquet", records=rec) is df
    HG.assert_no_holdout_rows(df.index[:6], "x", dataset="hl/d1/BTC.parquet", records=rec)
    # an open-ended window seals everything from its start
    with pytest.raises(HG.HoldoutGuardError, match="end of folder"):
        HG.assert_no_holdout_rows(_frame("2027-03-01", 2, tz="UTC").index, "x", dataset="lab/y2026/BTC.parquet", records=rec)


def test_a_record_must_name_both_the_purpose_and_the_window(tmp_path):
    rec = tmp_path / "holdout_openings.jsonl"
    rec.write_text("\n".join(json.dumps(r) for r in (
        {"name": "study_a", "windows": ["xyz_holdout"]},
        {"name": "study_b"},                                       # legacy record, no windows, not mapped
        {"name": "buy_the_breakers"},                              # legacy record mapped to lab_y2026
        "not a dict",
    )) + "\nnot json\n", encoding="utf-8")
    hl = _frame("2025-08-01", 3)
    xyz = _frame("2026-07-02", 3)
    HG.guard_frame(xyz, "study_a", dataset="hl/xyz/d1/xyz_TSLA.parquet", records=rec)
    with pytest.raises(HG.HoldoutGuardError):
        HG.guard_frame(hl, "study_a", dataset="hl/d1/BTC.parquet", records=rec)          # right purpose, wrong window
    with pytest.raises(HG.HoldoutGuardError):
        HG.guard_frame(xyz, "study_b", dataset="hl/xyz/d1/xyz_TSLA.parquet", records=rec)  # legacy, no window named
    HG.guard_frame(_frame("2026-02-01", 3), "buy_the_breakers", dataset="lab/y2026/BTC.parquet", records=rec)
    with pytest.raises(HG.HoldoutGuardError):
        HG.guard_frame(hl, "buy_the_breakers", dataset="hl/d1/BTC.parquet", records=rec)
    with pytest.raises(ValueError):
        HG.guard_frame(hl, "", dataset="hl/d1/BTC.parquet", records=rec)


def test_open_once_with_windows_admits_exactly_those_windows(tmp_path):
    src = tmp_path / "study.py"
    src.write_text("x = 1\n", encoding="utf-8")
    opened = tmp_path / "reports" / "w62_holdouts_opened.txt"
    assert ho.open_once("w62_study", opened, str(src), windows=("xyz_holdout",)) is False
    rec = opened.parent / ho.RECORDS
    line = json.loads(rec.read_text(encoding="utf-8").splitlines()[-1])
    assert line["windows"] == ["xyz_holdout"] and line["name"] == "w62_study"
    HG.guard_frame(_frame("2026-08-01", 5), "w62_study", dataset="hl/xyz/d1/xyz_SP500.parquet", records=rec)
    with pytest.raises(HG.HoldoutGuardError):
        HG.guard_frame(_frame("2026-08-01", 5), "w62_study", dataset="lab/y2026/BTC.parquet", records=rec)
    with pytest.raises(SystemExit):                                                      # still opened once
        ho.open_once("w62_study", opened, str(src), windows=("xyz_holdout",))
    # without windows the record is exactly the pre-W62 shape
    ho.open_once("w62_plain", opened, str(src))
    plain = json.loads(rec.read_text(encoding="utf-8").splitlines()[-1])
    assert "windows" not in plain and plain["name"] == "w62_plain"


def test_clip_to_development_drops_sealed_rows_only():
    df = _frame("2025-06-28", 8, tz="UTC")
    out = HG.clip_to_development(df, dataset="hl/d1/BTC.parquet")
    assert list(out.index.strftime("%Y-%m-%d")) == ["2025-06-28", "2025-06-29", "2025-06-30"]
    s = df["c"]
    assert len(HG.clip_to_development(s, dataset="funding/binance_BTCUSDT.parquet")) == 0      # all inside 2025-01-01..2026-09-30
    assert HG.clip_to_development(df, dataset="lab/build/BTC.parquet") is df
    hourly = _frame("2026-11-06 20:00", 8, freq="h")
    assert list(HG.clip_to_development(hourly, dataset="hl/xyz/d1/x.parquet").index.strftime("%d %H")) == ["07 00", "07 01", "07 02",
                                                                                                         "07 03"]
    assert HG.last_development_day("hl/d1", "2026-09-30") == "2025-06-30"
    assert HG.last_development_day("lab/build", "2026-09-30") == "2026-09-30"


# ------------------------------------------------------------------------------------------------ 4. the two modules
def _write_lake(root: Path, coins, start="2024-01-01", end="2026-10-31") -> None:
    days = pd.date_range(start, end, freq="D")
    hours = pd.date_range(start, end, freq="8h")
    (root / "hl" / "d1").mkdir(parents=True)
    (root / "funding").mkdir(parents=True)
    rng = np.random.default_rng(6)
    for i, c in enumerate(coins):
        px = 100.0 * (1 + i) * np.exp(np.cumsum(rng.normal(0, 0.02, len(days))))
        pd.DataFrame({"o": px, "h": px * 1.01, "l": px * 0.99, "c": px, "v": 1e6}, index=days).to_parquet(root / "hl" / "d1" / f"{c}.parquet")
        pd.DataFrame({"rate": 1e-5}, index=hours).to_parquet(root / "funding" / f"hyperliquid_{c}.parquet")
        pd.DataFrame({"rate": 1e-4}, index=hours).to_parquet(root / "funding" / f"binance_{c}USDT.parquet")


def test_master_fund_ab_v2_reads_no_sealed_row(tmp_path):
    from apex.fund import master_fund_ab_v2_upgrade as MF

    assert MF.REAL_WINDOW_END == HG.last_development_day("hl/d1", "2026-09-30") == "2025-06-30"
    _write_lake(tmp_path, ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK"))
    panel = MF.load_real_local_lake_panel(tmp_path)
    assert panel.dates[0] == MF.REAL_WINDOW_START and panel.dates[-1] == "2025-06-30"
    for coin in panel.crypto_coins:
        assert max(panel.hl_ohlc[coin]) <= "2025-06-30" and max(panel.hl_funding[coin]) <= "2025-06-30"
        assert max(panel.binance_funding[coin]) <= "2024-12-31"                   # binance_858_holdout starts 2025-01-01
    # asking for the old window still cannot reach a sealed row
    wide = MF.load_real_local_lake_panel(tmp_path, end_date="2026-09-30")
    assert wide.dates[-1] == "2025-06-30"


def test_cherry_pick_allocator_dev_frame_clips_and_asserts(tmp_path):
    from apex import max_profit_cherry_pick_allocator as AL

    p = tmp_path / "hl" / "xyz" / "d1" / "xyz_TSLA.parquet"
    df = _frame("2026-06-28", 140)
    out = AL._dev_frame(df, tmp_path, p)
    days = set(out.index.strftime("%Y-%m-%d"))
    assert "2026-06-30" in days and "2026-07-01" not in days and "2026-11-06" not in days and "2026-11-07" in days
    assert AL._dev_frame(df, tmp_path, tmp_path / "live_hl" / "BTC_1h.parquet") is df
    assert AL.HOLDOUT_GUARD_PURPOSE == "max_profit_cherry_pick_allocator"
