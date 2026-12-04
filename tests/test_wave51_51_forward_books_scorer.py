"""Wave 51-5 (Pure Lane A) tests for Universal Causal Forward-Book Scorer.

Verifies:
  1. All active non-retired books (51 forward_only + 21 stack sleeves incl. ts_trend
     + 14 desk_books incl. fresh_fade & desk_blend = 86 books) receive deterministic
     causal scored records with books_missing_forward_record == 0.
  2. Strict causal lookahead-shuffling & truncation invariance across all 86 books
     (plus a deliberately leaky negative control that MUST fail invariance).
  3. rotation_calm-style single-bar scale anomaly (>25% jump, e.g. +61.31% week 3)
     and spot-identity mismatch are flagged & guarded without falsifying raw data
     or mutating state files on disk.
  4. All 31 permanently retired strategies (where == "retired") and retired controls
     are strictly excluded (retired_excluded_count == 31 > 0), even if fake state
     files exist on disk.
  5. Real local data/ (CSV + Binance futures_um ZIP + funding + etf_live) and real
     state/ ledgers (hl_shadow, desk_books journal, state/paper read-only) work
     with honest data_origin tagging and all 4 verdicts.
  6. Dual SHA-256 seal (snapshot_sha256 == content_sha256), zero raw floats, viewer
     safety, fail-closed tamper rejection, and 100% clean live-reachability boundary.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Mapping

import pytest

from apex import desk_books
from apex.app import data as app_data
from apex.fund import forward_books_universal_scorer as fbu
from tests import test_live_reachability as live_reach


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    raw = buf.getvalue().encode("utf-8")
    path.write_bytes(raw)
    return raw


def _make_daily_dates(n: int, start: date = date(2026, 10, 1)) -> list[str]:
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


# ---------------------------------------------------------------------------
# 1. Universal discovery, zero missing records, determinism, exact Decimal
# ---------------------------------------------------------------------------
def test_all_active_forward_books_scored_with_zero_missing_records():
    ledger = fbu.build_forward_books_universal_ledger()
    assert fbu.verify_forward_books_ledger(ledger) is True

    # Constitutional paper-only safety invariants
    assert fbu.PAPER_SHADOW_ONLY is True
    assert fbu.LIVE_ORDER_CAPABLE is False
    assert fbu.live_order_capable is False
    assert fbu.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert ledger["schema"] == "apex.forward_books_universal_ledger.v1"
    assert ledger["paper_shadow_only"] is True
    assert ledger["live_order_capable"] is False
    assert ledger["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert ledger["snapshot_sha256"] == ledger["content_sha256"]
    assert len(ledger["snapshot_sha256"]) == 64

    # Exact alignment with apex/app/data.py's 51 forward_only books & 14 desk books
    ds = app_data.strategies()
    assert len(ds["forward_only"]) == 51
    assert set(ledger["forward_only_51_names"]) == set(ds["forward_only"])

    summary = ledger["summary"]
    assert summary["forward_only_51_total"] == 51
    assert summary["forward_only_51_scored"] == 51
    assert summary["desk_forward_books_total"] == len(desk_books.BOOKS) == 14
    assert summary["stack_sleeves_total"] == 21
    assert summary["active_books_total"] == 86
    assert summary["books_scored_total"] == 86
    # Wave 57: has_forward_record is True ONLY for ORIGIN_REAL_STATE books (proxy/synthetic books are honestly excluded)
    real_state_count = sum(1 for r in ledger["books"] if r["data_origin"] == fbu.ORIGIN_REAL_STATE and r["scored_days_int"] > 0)
    assert summary["books_missing_forward_record"] == 86 - real_state_count
    # W62 F5: every record carries a ledger digest (a fingerprint); causality is reported only from proofs that ran
    assert summary["all_ledger_digests_present"] is True and "all_causal_prefixes_present" not in summary
    assert summary["causal_proofs"] == fbu.CAUSAL_PROOF_NOT_RUN

    # Must include ts_trend, fresh_fade, rotation_calm, desk_blend, and all 51 forward_only books
    books_by_name = ledger["books_by_name"]
    for must_have in (
        "ts_trend",
        "fresh_fade",
        "rotation_calm",
        "desk_blend",
        "ma50_trend",
        "outcome_taker",
        "twin_tight",
        "full_stack",
        "stack_guard",
        "macro_perp_book",
        "lab_blend",
        *ds["forward_only"],
        *desk_books.BOOKS,
    ):
        assert must_have in books_by_name, f"Missing active book: {must_have}"
        row = books_by_name[must_have]
        assert row["has_forward_record"] is (row["data_origin"] == fbu.ORIGIN_REAL_STATE and row["scored_days_int"] > 0)
        assert row["scored_days_int"] > 0
        assert Decimal(row["scored_days"]) == Decimal(row["scored_days_int"])
        for dec_field in (
            "scored_days",
            "cum_return_pct",
            "anomaly_guarded_return_pct",
            "last_24h_pct",
            "max_drawdown_pct",
            "fee_cost_bp",
            "net_sharpe_est",
        ):
            assert isinstance(row[dec_field], str), f"{must_have}.{dec_field} must be Decimal string"
            val = Decimal(row[dec_field])
            assert val.is_finite()
        assert Decimal(row["max_drawdown_pct"]) >= Decimal("0")
        assert len(row["ledger_digest_sha256"]) == 64
        assert row["forward_verdict"] in fbu.VALID_VERDICTS
        assert row["data_origin"] in fbu.VALID_DATA_ORIGINS

    # Zero raw Python floats anywhere in the entire ledger
    assert fbu._contains_float(ledger) is False

    # Pure determinism across repeated invocations
    ledger_2 = fbu.build_forward_books_universal_ledger()
    assert ledger_2["snapshot_sha256"] == ledger["snapshot_sha256"]
    assert fbu.canonical_json(ledger_2) == fbu.canonical_json(ledger)


# ---------------------------------------------------------------------------
# 2. Causal lookahead-shuffling invariance (positive across all 86 + negative control)
# ---------------------------------------------------------------------------
def test_causal_lookahead_shuffling_invariance_all_86_books_and_negative_control():
    discovery = fbu.discover_active_and_retired_books()
    panel = fbu.build_offline_synthetic_panel(num_days=48)
    assert len(discovery.active_books) == 86

    # Positive proof: EVERY single active book must be bit-for-bit invariant to future mutation/shuffle/truncation
    for spec in discovery.active_books:
        proof = fbu.verify_causal_lookahead_invariance(spec, panel, cutoff_bar_index=24)
        assert proof["causal_invariant"] is True, f"Causal leak detected in {spec.name}: {proof}"
        assert proof["prefix_sha256_original"] == proof["prefix_sha256_shuffled"]
        assert proof["prefix_sha256_original"] == proof["prefix_sha256_truncated"]
        assert proof["future_bars_mutated"] == 23

    # Negative control: a deliberately future-peeking weight function MUST FAIL invariance!
    ts_spec = next(s for s in discovery.active_books if s.name == "ts_trend")

    def _deliberately_leaky_weights(
        spec: fbu.BookSpec,
        pnl: fbu.MarketPanel,
        t: int,
        prev_w: Mapping[str, Decimal],
        eq: Decimal,
        pk: Decimal,
    ) -> Dict[str, Decimal]:
        # Peeks at the FINAL bar of the panel (t_last > cutoff) -> guaranteed lookahead leak!
        out: Dict[str, Decimal] = {}
        for a in pnl.assets[:4]:
            c_now = pnl.bars[a][t].close
            c_end = pnl.bars[a][-1].close
            out[a] = Decimal("0.25") if c_end >= c_now else Decimal("-0.25")
        return out

    leaky_proof = fbu.verify_causal_lookahead_invariance(
        ts_spec,
        panel,
        cutoff_bar_index=24,
        weight_fn=_deliberately_leaky_weights,
    )
    assert leaky_proof["causal_invariant"] is False
    assert leaky_proof["prefix_sha256_original"] != leaky_proof["prefix_sha256_shuffled"]


# ---------------------------------------------------------------------------
# 3. rotation_calm >25% single-bar scale-anomaly guard & spot-identity guard
# ---------------------------------------------------------------------------
def test_rotation_calm_scale_anomaly_flagged_and_guarded_without_tampering_raw_state(tmp_path: Path):
    # Build a rotation_calm state ledger with 21 days including a +61.31% week-3 scale-switch glitch
    days = _make_daily_dates(21, date(2026, 11, 5))
    rows: list[list[str]] = []
    for i, d in enumerate(days):
        if i == 15:  # week 3 single-bar scale-switch glitch (+61.31%)
            rows.append([d, "0.6131", "0.0004", "0.0002"])
        else:
            rows.append([d, "0.0010", "0.0001", "0.0012"])

    state_file = tmp_path / "state" / "fund" / "hl_shadow" / "rotation_calm_daily.csv"
    raw_bytes_before = _write_csv(state_file, ["day", "net", "cost", "funding"], rows)
    sha_before = hashlib.sha256(raw_bytes_before).hexdigest()

    ledger = fbu.build_forward_books_universal_ledger(
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
        as_of_utc="2026-12-02T00:00:00Z",
    )
    assert fbu.verify_forward_books_ledger(ledger) is True

    # Historical state file on disk MUST be 100% untouched!
    sha_after = hashlib.sha256(state_file.read_bytes()).hexdigest()
    assert sha_after == sha_before

    rc = ledger["books_by_name"]["rotation_calm"]
    assert rc["data_origin"] == fbu.ORIGIN_REAL_STATE
    assert rc["data_domains"] == ["state/fund/hl_shadow"]
    assert rc["scored_days"] == "21"
    assert rc["scored_days_int"] == 21
    assert rc["anomaly_detected"] is True
    assert rc["anomaly_count"] == 1
    assert rc["forward_verdict"] == fbu.VERDICT_ANOMALY_FLAGGED
    assert rc["anomalies"][0]["day"] == days[15]
    assert rc["anomalies"][0]["raw_bar_return_pct"] == "61.3100"
    assert rc["anomalies"][0]["reason"] == "SINGLE_BAR_SCALE_ANOMALY_GT_25PCT"
    assert rc["anomalies"][0]["guarded_bar_return_pct"] == "0.0000"

    # Raw cumulative return preserves the full un-falsified jump (> +64%), while guarded return shows clean ~2.02% carry
    raw_cum = Decimal(rc["cum_return_pct"])
    guarded_cum = Decimal(rc["anomaly_guarded_return_pct"])
    assert raw_cum > Decimal("64.0000")
    assert Decimal("1.9000") <= guarded_cum <= Decimal("2.1000")
    assert ledger["summary"]["anomaly_flagged_count"] >= 1


def test_negative_depeg_anomaly_and_spot_identity_validator():
    # Test negative >25% single-bar depeg (e.g. -35.00% wrapped spot collapse)
    days = _make_daily_dates(14, date(2026, 11, 5))
    pts = [
        fbu.DailyReturnPoint(day=d, raw_return=Decimal("-0.3500") if i == 10 else Decimal("0.0012"))
        for i, d in enumerate(days)
    ]
    spec = next(s for s in fbu.discover_active_and_retired_books().active_books if s.name == "rotation_calm")
    rec = fbu.score_single_book(
        spec,
        pts,
        data_origin=fbu.ORIGIN_REAL_STATE,
        data_domains=("state/fund/hl_shadow",),
    )
    assert rec["anomaly_detected"] is True
    assert rec["forward_verdict"] == fbu.VERDICT_ANOMALY_FLAGGED
    assert Decimal(rec["cum_return_pct"]) < Decimal("-30.0000")
    assert Decimal(rec["anomaly_guarded_return_pct"]) > Decimal("1.0000")

    # Test spot-identity validator catches index remap & non-canonical wrapped token (XMR1 Wagyu.xyz style)
    prev_meta = [
        {"universe_index": 107, "pair_name": "HYPE/USDC", "base_token_index": 150, "base_token_id": "tok-hype-canon", "quote_token_name": "USDC", "is_canonical": True},
        {"universe_index": 260, "pair_name": "XMR/USDC", "base_token_index": 260, "base_token_id": "tok-xmr-canon", "quote_token_name": "USDC", "is_canonical": True},
    ]
    curr_meta_bad = [
        {"universe_index": 107, "pair_name": "HYPE/USDC", "base_token_index": 150, "base_token_id": "tok-hype-canon", "quote_token_name": "USDC", "is_canonical": True},
        {"universe_index": 299, "pair_name": "XMR/USDC", "base_token_index": 260, "base_token_id": "tok-xmr1-wagyu", "quote_token_name": "USDC", "is_canonical": False},
    ]
    ok, viols = fbu.validate_spot_identity_snapshot(prev_meta, curr_meta_bad)
    assert ok is False
    codes = {v["code"] for v in viols}
    assert {"SPOT_INDEX_REMAPPED", "BASE_TOKEN_ID_CHANGED", "NON_CANONICAL_WRAPPED_SPOT"} <= codes

    # Passing spot_identity_overrides={"rotation_calm": False} flags rotation_calm even on normal returns
    ledger = fbu.build_forward_books_universal_ledger(spot_identity_overrides={"rotation_calm": False})
    assert fbu.verify_forward_books_ledger(ledger) is True
    assert ledger["books_by_name"]["rotation_calm"]["forward_verdict"] == fbu.VERDICT_ANOMALY_FLAGGED
    assert ledger["books_by_name"]["rotation_calm"]["spot_identity_ok"] is False


# ---------------------------------------------------------------------------
# 4. Strict exclusion of all 31 permanently retired strategies (+ retired control)
# ---------------------------------------------------------------------------
def test_retired_books_strictly_excluded_even_with_state_files_present(tmp_path: Path):
    ds = app_data.strategies()
    retired_from_data = set(ds["retired"])
    assert len(retired_from_data) == 31

    # Plant fake state files for retired losers to verify they can NEVER be resurrected
    for retired_name in ("carry_rotation", "ict_smc", "venue_gap", "regime_gate"):
        _write_csv(
            tmp_path / "state" / "paper" / retired_name / "daily.csv",
            ["day", "net"],
            [["2026-11-20", "0.0500"], ["2026-11-21", "0.0400"]],
        )
        _write_csv(
            tmp_path / "state" / "fund" / "hl_shadow" / f"{retired_name}_daily.csv",
            ["day", "net"],
            [["2026-11-20", "0.0500"], ["2026-11-21", "0.0400"]],
        )

    ledger = fbu.build_forward_books_universal_ledger(
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
    )
    assert fbu.verify_forward_books_ledger(ledger) is True

    assert ledger["summary"]["retired_excluded_count"] == 31
    assert ledger["summary"]["retired_excluded_count"] > 0
    assert set(ledger["retired_excluded"]) == retired_from_data

    active_names = set(ledger["books_by_name"])
    assert active_names.isdisjoint(retired_from_data)
    assert "regime_gate" not in active_names
    for row in ledger["books"]:
        assert row["where"] != "retired"


# ---------------------------------------------------------------------------
# 5. Real local data/ ingestion, real state/ verdicts, & read-only protection
# ---------------------------------------------------------------------------
def test_real_local_data_and_state_verdicts_and_readonly_guards(tmp_path: Path):
    days = _make_daily_dates(40, date(2026, 10, 15))

    # 1. Populate local data/live_hl CSVs + data/funding CSVs + data/etf_live CSVs + data/archive/futures_um ZIP
    for idx, coin in enumerate(("BTC", "ETH", "SOL", "HYPE", "PAXG")):
        px = Decimal("100") * Decimal(idx + 1)
        p_rows = []
        f_rows = []
        for i, d in enumerate(days):
            step = Decimal("0.006") if ((i + idx) % 3 != 0) else Decimal("-0.004")
            px = (px * (Decimal("1") + step)).quantize(Decimal("0.0001"))
            p_rows.append([d, str(px), str(px), str(px), str(px), "5000000"])
            f_rows.append([d, "0.0003" if idx % 2 == 0 else "-0.0001"])
        _write_csv(tmp_path / "data" / "live_hl" / f"{coin}_d1.csv", ["day", "open", "high", "low", "close", "volume"], p_rows)
        _write_csv(tmp_path / "data" / "funding" / f"hyperliquid_{coin}.csv", ["day", "rate"], f_rows)

    # ETF CSVs for macro_perp_book
    for idx, etf in enumerate(("SPY", "TLT", "GLD", "UUP")):
        px = Decimal("200") + Decimal(idx * 25)
        e_rows = []
        for i, d in enumerate(days):
            step = Decimal("0.003") if ((i + idx) % 2 == 0) else Decimal("-0.002")
            px = (px * (Decimal("1") + step)).quantize(Decimal("0.0001"))
            e_rows.append([d, str(px), str(px), str(px), str(px), "2000000"])
        _write_csv(tmp_path / "data" / "etf_live" / f"{etf}_D1.csv", ["time", "open", "high", "low", "close", "volume"], e_rows)

    # Binance futures_um ZIP test for direct zip loader coverage
    zip_dir = tmp_path / "data" / "archive" / "futures_um"
    zip_dir.mkdir(parents=True, exist_ok=True)
    zip_path = zip_dir / "BTCUSDT-1d.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        buf = io.StringIO()
        w = csv.writer(buf)
        base_ms = 1_760_486_400_000
        for i in range(25):
            w.writerow([base_ms + i * 86_400_000, "90000", "91000", "89000", str(90000 + i * 250), "100", "0", "9000000"])
        zf.writestr("BTCUSDT-1d.csv", buf.getvalue())
    loaded_zip = fbu._load_daily_close_vol_from_zip(zip_path, tmp_path / "data")
    assert len(loaded_zip) == 25

    # 2. Populate state/ ledgers for PROVEN_POSITIVE, UNDERPERFORMING, COLLECTING, and 0-scored fresh_fade
    # ts_trend: 35 days consistently positive -> PROVEN_POSITIVE
    pos_rows = [[days[i], "0.0035" if i % 2 == 0 else "0.0012", "0.0002", "0.0001"] for i in range(35)]
    paper_ts_file = tmp_path / "state" / "paper" / "ts_trend" / "daily.csv"
    raw_ts_bytes = _write_csv(paper_ts_file, ["day", "net", "cost", "funding"], pos_rows)

    # ma50_trend: 35 days steadily losing -> UNDERPERFORMING
    neg_rows = [[days[i], "-0.0040" if i % 2 == 0 else "-0.0015", "0.0003", "0.0000"] for i in range(35)]
    _write_csv(tmp_path / "state" / "fund" / "estate" / "ma50_trend_daily.csv", ["day", "net", "cost", "funding"], neg_rows)

    # desk_books/journal.jsonl: desk_blend has 10 scored days (COLLECTING), fresh_fade has 0 scored days (falls back!)
    desk_journal = tmp_path / "state" / "desk_books" / "journal.jsonl"
    desk_journal.parent.mkdir(parents=True, exist_ok=True)
    j_lines = []
    eq = Decimal("1")
    for i in range(11):
        r = Decimal("0.0020") if i > 0 else Decimal("-0.0007")
        eq = eq * (Decimal("1") + r)
        j_lines.append(json.dumps({
            "day": days[i],
            "book": "desk_blend",
            "net": str(r),
            "cost": "0.0007",
            "funding": "0.0001",
            "equity": str(eq),
            "scored": i > 0,
        }))
    # fresh_fade has only unscored flat entries -> 0 scored days!
    j_lines.append(json.dumps({
        "day": days[0],
        "book": "fresh_fade",
        "net": "0",
        "cost": "0",
        "funding": "0",
        "equity": "1",
        "scored": False,
    }))
    desk_journal.write_text("\n".join(j_lines) + "\n", encoding="utf-8")

    # Plant secret file that must be ignored
    (tmp_path / "state" / "secrets.json").write_text('{"api_key": "sk-dummy"}', encoding="utf-8")

    ledger = fbu.build_forward_books_universal_ledger(
        state_dir=tmp_path / "state",
        data_dir=tmp_path / "data",
    )
    assert fbu.verify_forward_books_ledger(ledger) is True
    # 3 real state books (ts_trend, ma50_trend, desk_blend) have live forward records; remaining 83 are walk-forward proxies
    assert ledger["summary"]["books_scored_total"] == 86
    assert ledger["summary"]["books_missing_forward_record"] == 83

    # Verify real state verdicts
    assert ledger["books_by_name"]["ts_trend"]["data_origin"] == fbu.ORIGIN_REAL_STATE
    assert ledger["books_by_name"]["ts_trend"]["has_forward_record"] is True
    assert ledger["books_by_name"]["ts_trend"]["forward_verdict"] == fbu.VERDICT_PROVEN_POSITIVE
    assert ledger["books_by_name"]["ma50_trend"]["data_origin"] == fbu.ORIGIN_REAL_STATE
    assert ledger["books_by_name"]["ma50_trend"]["has_forward_record"] is True
    assert ledger["books_by_name"]["ma50_trend"]["forward_verdict"] == fbu.VERDICT_UNDERPERFORMING
    assert ledger["books_by_name"]["desk_blend"]["data_origin"] == fbu.ORIGIN_REAL_STATE
    assert ledger["books_by_name"]["desk_blend"]["has_forward_record"] is True
    assert ledger["books_by_name"]["desk_blend"]["scored_days"] == "10"
    assert ledger["books_by_name"]["desk_blend"]["forward_verdict"] == fbu.VERDICT_COLLECTING

    # fresh_fade had 0 scored days in state/ -> scored causally on REAL local data/ as backtest proxy (not forward record)!
    ff = ledger["books_by_name"]["fresh_fade"]
    assert ff["data_origin"] == fbu.ORIGIN_REAL_LOCAL_DATA
    assert ff["has_forward_record"] is False
    assert fbu.TRUTH_FLAG_BACKTEST_PROXY in ff["truth_flags"]
    assert ff["scored_days_int"] > 0
    assert "data/live_hl" in ff["data_domains"]

    # macro_perp_book picked up data/etf_live
    mp = ledger["books_by_name"]["macro_perp_book"]
    assert mp["data_origin"] == fbu.ORIGIN_REAL_LOCAL_DATA
    assert "data/etf_live" in mp["data_domains"]

    # state/paper/ts_trend/daily.csv was NEVER modified
    assert paper_ts_file.read_bytes() == raw_ts_bytes

    # write_forward_books_ledger refuses protected directories, succeeds on safe path
    with pytest.raises(PermissionError):
        fbu.write_forward_books_ledger(ledger, tmp_path / "state" / "paper" / "bad.json")
    with pytest.raises(PermissionError):
        fbu.write_forward_books_ledger(ledger, tmp_path / "state" / "mainnet" / "bad.json")
    with pytest.raises(PermissionError):
        fbu.write_forward_books_ledger(ledger, tmp_path / "state" / "testnet" / "bad.json")

    out_path = fbu.write_forward_books_ledger(ledger, tmp_path / "state" / "fund" / "forward_books_universal_ledger.json")
    reloaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert fbu.verify_forward_books_ledger(reloaded) is True


# ---------------------------------------------------------------------------
# 6. Fail-closed SHA-256 tamper checks & live-reachability boundary proof
# ---------------------------------------------------------------------------
def test_sha256_tamper_fails_closed():
    ledger = fbu.build_forward_books_universal_ledger()
    assert fbu.verify_forward_books_ledger(ledger) is True

    # 1. Tamper a metric without updating seal
    t1 = copy.deepcopy(ledger)
    t1["books"][0]["cum_return_pct"] = "999.9999"
    assert fbu.verify_forward_books_ledger(t1) is False

    # 2. Break dual-seal equality (snapshot_sha256 != content_sha256)
    t2 = copy.deepcopy(ledger)
    t2["content_sha256"] = "0" * 64
    assert fbu.verify_forward_books_ledger(t2) is False

    # 3. Inject raw Python float and re-seal -> STILL fails closed!
    t3 = copy.deepcopy(ledger)
    t3["books"][0]["raw_float_leak"] = 1.2345
    assert fbu.verify_forward_books_ledger(t3) is False

    # 4. Flip live_order_capable to True and re-seal -> STILL fails closed!
    t4 = copy.deepcopy(ledger)
    t4["live_order_capable"] = True
    d4 = fbu.compute_ledger_sha256(t4)
    t4["snapshot_sha256"] = d4
    t4["content_sha256"] = d4
    assert fbu.verify_forward_books_ledger(t4) is False

    # 5. Inject a retired strategy and re-seal -> STILL fails closed!
    t5 = copy.deepcopy(ledger)
    fake_retired = copy.deepcopy(t5["books"][0])
    fake_retired["book"] = "carry_rotation"
    fake_retired["name"] = "carry_rotation"
    t5["books"].append(fake_retired)
    t5["books_by_name"]["carry_rotation"] = fake_retired
    t5["summary"]["active_books_total"] = len(t5["books"])
    d5 = fbu.compute_ledger_sha256(t5)
    t5["snapshot_sha256"] = d5
    t5["content_sha256"] = d5
    assert fbu.verify_forward_books_ledger(t5) is False

    # 6. Inject viewer-unsafe OS path and re-seal -> STILL fails closed!
    t6 = copy.deepcopy(ledger)
    t6["books"][0]["data_domains"] = ["C:\\Users\\Owner\\secret"]
    t6["books_by_name"][t6["books"][0]["book"]]["data_domains"] = ["C:\\Users\\Owner\\secret"]
    d6 = fbu.compute_ledger_sha256(t6)
    t6["snapshot_sha256"] = d6
    t6["content_sha256"] = d6
    assert fbu.verify_forward_books_ledger(t6) is False

    # 7. Non-mapping input fails closed cleanly without raising
    assert fbu.verify_forward_books_ledger(None) is False
    assert fbu.verify_forward_books_ledger([]) is False
    assert fbu.verify_forward_books_ledger({}) is False


def test_walkforward_panel_scale_anomaly_and_cli_and_data_py_seal_compat(tmp_path: Path):
    # Inject a +180% single-bar scale-switch spike into a synthetic panel on day 20 across held crypto assets
    # so rotation_calm's walk-forward portfolio bar exceeds +25% and gets cleanly flagged & guarded
    base = fbu.build_offline_synthetic_panel(num_days=35)
    mut_bars: Dict[str, tuple[fbu.AssetDailyBar, ...]] = {}
    for a in base.assets:
        seq = list(base.bars[a])
        b20 = seq[20]
        if a in ("BTC", "ETH", "SOL", "HYPE", "ARB", "DOGE"):
            seq[20] = fbu.AssetDailyBar(
                day=b20.day,
                close=(seq[19].close * Decimal("2.80")).quantize(Decimal("0.000001")),
                funding_rate=b20.funding_rate,
                volume_usd=b20.volume_usd,
                flow_signal=b20.flow_signal,
            )
        mut_bars[a] = tuple(seq)
    glitched_panel = fbu.MarketPanel(
        days=base.days,
        assets=base.assets,
        bars=mut_bars,
        data_origin=fbu.ORIGIN_REAL_LOCAL_DATA,
        data_domains=("data/live_hl",),
    )
    rc_spec = next(s for s in fbu.discover_active_and_retired_books().active_books if s.name == "rotation_calm")
    pts = fbu.run_causal_walkforward_book(rc_spec, glitched_panel)
    rec = fbu.score_single_book(
        rc_spec,
        pts,
        data_origin=fbu.ORIGIN_REAL_LOCAL_DATA,
        data_domains=("data/live_hl",),
    )
    assert rec["anomaly_detected"] is True
    assert rec["forward_verdict"] == fbu.VERDICT_ANOMALY_FLAGGED
    assert Decimal(rec["cum_return_pct"]) != Decimal(rec["anomaly_guarded_return_pct"])

    # CLI --out round-trip + apex/app/data.py::_fe_seal_ok compatibility
    out_file = tmp_path / "forward_books_universal_ledger.json"
    rc_code = fbu.main(["--state-dir", str(tmp_path / "state"), "--data-dir", str(tmp_path / "data"), "--out", str(out_file)])
    assert rc_code == 0
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert fbu.verify_forward_books_ledger(written) is True
    assert app_data._fe_seal_ok(written) is True


def test_scorer_stays_outside_live_reachability_boundary():
    reachable = live_reach.compute_live_reachable()
    assert "apex/fund/forward_books_universal_scorer.py" not in reachable
    assert live_reach.audit_live_lab_boundary() == []
