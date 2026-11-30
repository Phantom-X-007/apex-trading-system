"""Comprehensive Wave 33-I (Pure Lane A) verification suite for `apex/paper_book_health_auditor.py`.

Covers:
1. Constitutional safety posture (`PAPER_SHADOW_ONLY=True`, `LIVE_ORDER_CAPABLE=False`),
   zero `apex.live.*` / forbidden broker/signer imports via AST, `live=True` refusal,
   and `state/mainnet` / `state/testnet` path refusal.
2. All 4 crystal-clear paper-book classification buckets & exact boundary ages:
   - `ACTIVE_LIVE_TICKING` (`<= 120` min),
   - `PAUSED_OR_SCHEDULED` (`2h..48h`),
   - `HISTORICAL_ARCHIVE` (`> 48h`, NOT a system failure),
   - `UNINITIALIZED_OR_CORRUPT` (empty dirs, empty files, corrupt/duplicate-key/NaN/Inf JSON/CSV/JSONL,
     invalid metrics, future timestamp skew).
3. Honest, noise-free `active_fleet_health` verdicts (`HEALTHY_LIVE`, `WARNING_STALE_ACTIVE`,
   `CORRUPT_BOOK_DETECTED`, `OFFLINE_NO_BOOKS`), plain-English summary bullets, and exact per-book cards.
4. Exact `decimal.Decimal` extraction of `equity_usd`, `pnl_usd`, `return_pct`, `open_positions_count`,
   `last_updated_utc`, and `age_minutes` across varied JSON, multi-sleeve carry, nested flagship,
   marathon tier, JSONL, and CSV paper-book formats.
5. Strict read-only invariant & spy verification proving `run.ps1`, `.env*`, keys, tokens, and
   secret files are NEVER opened and ZERO files on disk are created, edited, or deleted.
6. Clean CI graceful degradation when `state/paper/` is absent.
7. Viewer-safe zero-secret / zero-URL / zero-host-path / masked-address redaction & deterministic
   SHA-256 sealing + tamper detection (`apex.paper_book_health_audit.v1`).
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from apex import paper_book_health_auditor as auditor

FIXED_NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snapshot_tree_fingerprint(root: Path) -> Dict[str, Tuple[int, str]]:
    """Capture relative path -> (size_bytes, sha256) for strict read-only verification."""
    out: Dict[str, Tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_dir():
            out[rel + "/"] = (0, "DIR")
        elif p.is_file():
            raw = p.read_bytes()
            out[rel] = (len(raw), hashlib.sha256(raw).hexdigest())
    return out


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Pure Lane A AST & Forbidden State Refusal
# ---------------------------------------------------------------------------
def test_constitutional_flags_ast_purity_and_refusals(tmp_path: Path) -> None:
    assert auditor.PAPER_SHADOW_ONLY is True
    assert auditor.LIVE_ORDER_CAPABLE is False
    assert auditor.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert auditor.SCHEMA == "apex.paper_book_health_audit.v1"
    assert auditor.TARGET_CONTROL_CENTER_VERSION == "21.14.0"

    # AST verification: zero apex.live.* imports, zero network/signer/subprocess imports
    src = Path(auditor.__file__).resolve().read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {
        "subprocess",
        "urllib",
        "requests",
        "httpx",
        "socket",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), f"forbidden import {alias.name}"
                assert alias.name.split(".")[0] not in forbidden_modules, f"forbidden module {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), f"forbidden from-import {node.module}"
            assert node.module.split(".")[0] not in forbidden_modules, f"forbidden from-module {node.module}"

    with pytest.raises(PermissionError, match="PAPER_SHADOW_ONLY"):
        auditor.build_paper_book_health_snapshot(state_dir=tmp_path, now_utc=FIXED_NOW, live=True)

    mainnet_dir = tmp_path / "state" / "mainnet"
    mainnet_dir.mkdir(parents=True)
    with pytest.raises(PermissionError, match="mainnet"):
        auditor.build_paper_book_health_snapshot(state_dir=mainnet_dir, now_utc=FIXED_NOW)

    testnet_dir = tmp_path / "state" / "testnet"
    testnet_dir.mkdir(parents=True)
    with pytest.raises(PermissionError, match="testnet"):
        auditor.build_paper_book_health_snapshot(state_dir=testnet_dir, now_utc=FIXED_NOW)


# ---------------------------------------------------------------------------
# 2. All 4 Bucket Classifications & Exact Boundary Ages
# ---------------------------------------------------------------------------
def test_four_bucket_classification_and_exact_boundaries(tmp_path: Path) -> None:
    # Direct unit boundary checks
    assert auditor.classify_paper_book_bucket(Decimal("0.00")) == auditor.BUCKET_ACTIVE_LIVE_TICKING
    assert auditor.classify_paper_book_bucket(Decimal("15.00")) == auditor.BUCKET_ACTIVE_LIVE_TICKING
    assert auditor.classify_paper_book_bucket(Decimal("120.00")) == auditor.BUCKET_ACTIVE_LIVE_TICKING
    assert auditor.classify_paper_book_bucket(Decimal("120.01")) == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert auditor.classify_paper_book_bucket(Decimal("720.00")) == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert auditor.classify_paper_book_bucket(Decimal("2880.00")) == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert auditor.classify_paper_book_bucket(Decimal("2880.01")) == auditor.BUCKET_HISTORICAL_ARCHIVE
    assert auditor.classify_paper_book_bucket(Decimal("10000.00")) == auditor.BUCKET_HISTORICAL_ARCHIVE
    assert auditor.classify_paper_book_bucket(None) == auditor.BUCKET_UNINITIALIZED_OR_CORRUPT
    assert auditor.classify_paper_book_bucket(Decimal("5.00"), is_uninitialized=True) == auditor.BUCKET_UNINITIALIZED_OR_CORRUPT
    assert auditor.classify_paper_book_bucket(Decimal("5.00"), is_corrupt=True) == auditor.BUCKET_UNINITIALIZED_OR_CORRUPT

    paper = tmp_path / "state" / "paper"
    paper.mkdir(parents=True)

    # Bucket 1: ACTIVE_LIVE_TICKING (<= 120m: 10m and exact 120m boundary)
    (paper / "live_edge_book").mkdir()
    (paper / "live_edge_book" / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "230884.61",
            "net_pnl_usd": "30884.61",
            "return_pct": "15.44",
            "open_positions_count": 58,
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=10)),
        }),
        encoding="utf-8",
    )
    (paper / "edge_scanner").mkdir()
    (paper / "edge_scanner" / "latest.json").write_text(
        json.dumps({
            "engine_role": "READ_ONLY_PUBLIC_SCANNER",
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=120)),
            "total_live_signals": 53,
        }),
        encoding="utf-8",
    )

    # Bucket 2: PAUSED_OR_SCHEDULED (2h..48h: 14h weekend_fade & exact 48h monday_rebalance)
    (paper / "weekend_fade").mkdir()
    (paper / "weekend_fade" / "summary.json").write_text(
        json.dumps({
            "equity_usd": "51200.00",
            "starting_capital_usd": "50000.00",
            "open_positions_count": 2,
            "as_of_utc": _iso(FIXED_NOW - timedelta(hours=14)),
        }),
        encoding="utf-8",
    )
    (paper / "monday_rebalance").mkdir()
    (paper / "monday_rebalance" / "summary.json").write_text(
        json.dumps({
            "equity_usd": "100500.00",
            "starting_capital_usd": "100000.00",
            "open_positions_count": 4,
            "as_of_utc": _iso(FIXED_NOW - timedelta(hours=48)),
        }),
        encoding="utf-8",
    )

    # Bucket 3: HISTORICAL_ARCHIVE (> 48h: 49h & 6 days)
    (paper / "omni_market_stack").mkdir()
    (paper / "omni_market_stack" / "omni_stack_summary.json").write_text(
        json.dumps({
            "as_of_utc": _iso(FIXED_NOW - timedelta(hours=49)),
            "flagship_omni_stack": {
                "decimal_nav_accounting": {
                    "ending_nav_usd": "311183.59",
                    "starting_nav_usd": "200000.00",
                    "net_pnl_usd": "111183.59",
                }
            },
        }),
        encoding="utf-8",
    )
    (paper / "grand_main_stack").mkdir()
    (paper / "grand_main_stack" / "paper_book_state.json").write_text(
        json.dumps({
            "as_of_utc": _iso(FIXED_NOW - timedelta(days=6)),
            "nav_usd": "201707.77",
            "starting_nav_usd": "200000.00",
            "cum_net_pnl_usd": "1707.77",
            "held_weights": {"a": 0.5, "b": 0.5, "c": 0.0},
        }),
        encoding="utf-8",
    )

    # Bucket 4: UNINITIALIZED_OR_CORRUPT (empty uninitialized staging dir — NOT corrupt!)
    (paper / "sol_jito_bot" / "replays").mkdir(parents=True)

    snap = auditor.build_paper_book_health_snapshot(state_dir=paper, now_utc=FIXED_NOW)

    assert auditor.verify_snapshot_integrity(snap) is True
    assert snap["schema"] == "apex.paper_book_health_audit.v1"
    assert snap["target_control_center_version"] == "21.14.0"
    assert snap["active_fleet_health"] == auditor.FLEET_HEALTH_HEALTHY_LIVE
    assert snap["bucket_counts"] == {
        auditor.BUCKET_ACTIVE_LIVE_TICKING: 2,
        auditor.BUCKET_PAUSED_OR_SCHEDULED: 2,
        auditor.BUCKET_HISTORICAL_ARCHIVE: 2,
        auditor.BUCKET_UNINITIALIZED_OR_CORRUPT: 1,
    }
    assert snap["summary"]["uninitialized_empty_count"] == 1
    assert snap["summary"]["corrupt_books_count"] == 0

    cards = {c["book_name"]: c for c in snap["book_cards"]}
    assert cards["live_edge_book"]["bucket"] == auditor.BUCKET_ACTIVE_LIVE_TICKING
    assert cards["live_edge_book"]["human_title"] == "Live Edge Paper Book"
    assert "alpha families" in cards["live_edge_book"]["what_it_tests"].lower()
    assert cards["live_edge_book"]["age_minutes"] == "10.00"
    assert cards["live_edge_book"]["open_positions_count"] == 58

    assert cards["edge_scanner"]["bucket"] == auditor.BUCKET_ACTIVE_LIVE_TICKING
    assert cards["edge_scanner"]["age_minutes"] == "120.00"

    assert cards["weekend_fade"]["bucket"] == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert cards["weekend_fade"]["age_minutes"] == "840.00"
    assert cards["weekend_fade"]["return_pct"] == "2.4000"
    assert cards["monday_rebalance"]["bucket"] == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert cards["monday_rebalance"]["age_minutes"] == "2880.00"

    assert cards["omni_market_stack"]["bucket"] == auditor.BUCKET_HISTORICAL_ARCHIVE
    assert cards["omni_market_stack"]["equity_usd"] == "311183.59"
    assert cards["omni_market_stack"]["pnl_usd"] == "111183.59"
    assert cards["omni_market_stack"]["return_pct"] == "55.5918"
    assert "not a system failure" in cards["omni_market_stack"]["plain_english_status"].lower()

    assert cards["grand_main_stack"]["bucket"] == auditor.BUCKET_HISTORICAL_ARCHIVE
    assert cards["grand_main_stack"]["open_positions_count"] == 2  # non-zero weights only

    assert cards["sol_jito_bot"]["bucket"] == auditor.BUCKET_UNINITIALIZED_OR_CORRUPT
    assert cards["sol_jito_bot"]["is_uninitialized"] is True
    assert cards["sol_jito_bot"]["is_corrupt"] is False
    assert cards["sol_jito_bot"]["status_badge"] == "UNINITIALIZED"

    # Plain-English summary bullets explicitly clarify historical archives are NOT failures
    bullets_joined = " ".join(snap["summary_bullets"])
    assert "healthy" in bullets_joined.lower()
    assert "NOT a system failure" in bullets_joined
    assert "sol_jito_bot" in bullets_joined


# ---------------------------------------------------------------------------
# 3. Fleet Health State Machine: WARNING_STALE_ACTIVE, CORRUPT_BOOK_DETECTED, OFFLINE_NO_BOOKS
# ---------------------------------------------------------------------------
def test_fleet_health_warning_stale_when_no_active_or_stalled_continuous_runner(tmp_path: Path) -> None:
    # Case A: Zero active books (only paused & historical) -> WARNING_STALE_ACTIVE
    paper_a = tmp_path / "case_a" / "paper"
    paper_a.mkdir(parents=True)
    (paper_a / "weekend_fade").mkdir()
    (paper_a / "weekend_fade" / "summary.json").write_text(
        json.dumps({"equity_usd": "50000.00", "as_of_utc": _iso(FIXED_NOW - timedelta(hours=8))}),
        encoding="utf-8",
    )
    (paper_a / "omni_market_stack").mkdir()
    (paper_a / "omni_market_stack" / "omni_stack_summary.json").write_text(
        json.dumps({"as_of_utc": _iso(FIXED_NOW - timedelta(days=5)), "equity_usd": "200000.00"}),
        encoding="utf-8",
    )
    snap_a = auditor.build_paper_book_health_snapshot(state_dir=paper_a, now_utc=FIXED_NOW)
    assert snap_a["active_fleet_health"] == auditor.FLEET_HEALTH_WARNING_STALE_ACTIVE
    assert auditor.verify_snapshot_integrity(snap_a) is True

    # Case B: One active book + one continuous 15m runner stalled at 5h ago -> WARNING_STALE_ACTIVE
    paper_b = tmp_path / "case_b" / "paper"
    paper_b.mkdir(parents=True)
    (paper_b / "edge_scanner").mkdir()
    (paper_b / "edge_scanner" / "latest.json").write_text(
        json.dumps({"as_of_utc": _iso(FIXED_NOW - timedelta(minutes=5))}),
        encoding="utf-8",
    )
    (paper_b / "live_edge_book").mkdir()
    (paper_b / "live_edge_book" / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "210000.00",
            "net_pnl_usd": "10000.00",
            "as_of_utc": _iso(FIXED_NOW - timedelta(hours=5)),
        }),
        encoding="utf-8",
    )
    snap_b = auditor.build_paper_book_health_snapshot(state_dir=paper_b, now_utc=FIXED_NOW)
    assert snap_b["active_fleet_health"] == auditor.FLEET_HEALTH_WARNING_STALE_ACTIVE
    assert snap_b["summary"]["stale_continuous_active_books"] == ["live_edge_book"]
    cards_b = {c["book_name"]: c for c in snap_b["book_cards"]}
    assert cards_b["live_edge_book"]["bucket"] == auditor.BUCKET_PAUSED_OR_SCHEDULED
    assert cards_b["live_edge_book"]["status_badge"] == "STALE_ACTIVE"


def test_corrupt_books_fail_closed_and_trigger_corrupt_fleet_health(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()

    # One healthy active book
    (paper / "live_edge_book").mkdir()
    (paper / "live_edge_book" / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "100000.00",
            "net_pnl_usd": "1000.00",
            "open_positions_count": 3,
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=5)),
        }),
        encoding="utf-8",
    )

    # Corrupt 1: broken JSON syntax
    (paper / "bad_json_book").mkdir()
    (paper / "bad_json_book" / "summary.json").write_text("{not valid json", encoding="utf-8")

    # Corrupt 2: NaN JSON constant
    (paper / "nan_book").mkdir()
    (paper / "nan_book" / "summary.json").write_text(
        '{"equity_usd": NaN, "as_of_utc": "2026-11-30T11:55:00Z"}',
        encoding="utf-8",
    )

    # Corrupt 3: Duplicate JSON key
    (paper / "dup_key_book").mkdir()
    (paper / "dup_key_book" / "summary.json").write_text(
        '{"equity_usd": "100.00", "equity_usd": "200.00", "as_of_utc": "2026-11-30T11:55:00Z"}',
        encoding="utf-8",
    )

    # Corrupt 4: Boolean equity / invalid metric
    (paper / "bool_metric_book").mkdir()
    (paper / "bool_metric_book" / "summary.json").write_text(
        json.dumps({"equity_usd": True, "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=5))}),
        encoding="utf-8",
    )

    # Corrupt 5: Future timestamp skew (> 5 min ahead)
    (paper / "future_skew_book").mkdir()
    (paper / "future_skew_book" / "summary.json").write_text(
        json.dumps({"equity_usd": "50000.00", "as_of_utc": _iso(FIXED_NOW + timedelta(minutes=30))}),
        encoding="utf-8",
    )

    # Corrupt 6: CSV with Infinity
    (paper / "inf_csv_book").mkdir()
    (paper / "inf_csv_book" / "summary.csv").write_text(
        "last_updated_utc,equity_usd,pnl_usd,open_positions_count\n"
        "2026-11-30T11:55:00Z,Infinity,10.00,1\n",
        encoding="utf-8",
    )

    # Corrupt 7: Negative open_positions_count
    (paper / "neg_pos_book").mkdir()
    (paper / "neg_pos_book" / "summary.json").write_text(
        json.dumps({"equity_usd": "50000.00", "open_positions_count": -2, "as_of_utc": _iso(FIXED_NOW)}),
        encoding="utf-8",
    )

    # Empty JSON file -> uninitialized (not corrupt)
    (paper / "empty_file_book").mkdir()
    (paper / "empty_file_book" / "summary.json").write_text("   \n", encoding="utf-8")

    snap = auditor.build_paper_book_health_snapshot(state_dir=paper, now_utc=FIXED_NOW)

    assert auditor.verify_snapshot_integrity(snap) is True
    assert snap["active_fleet_health"] == auditor.FLEET_HEALTH_CORRUPT_BOOK_DETECTED
    assert snap["summary"]["corrupt_books_count"] == 7
    assert snap["summary"]["uninitialized_empty_count"] == 1
    assert snap["bucket_counts"][auditor.BUCKET_UNINITIALIZED_OR_CORRUPT] == 8
    # Corrupt books are excluded from active totals
    assert snap["summary"]["active_equity_usd"] == "100000.00"
    assert snap["summary"]["active_pnl_usd"] == "1000.00"
    assert snap["summary"]["active_open_positions_count"] == 3

    cards = {c["book_name"]: c for c in snap["book_cards"]}
    for bad in ("bad_json_book", "nan_book", "dup_key_book", "bool_metric_book", "future_skew_book", "inf_csv_book", "neg_pos_book"):
        assert cards[bad]["bucket"] == auditor.BUCKET_UNINITIALIZED_OR_CORRUPT
        assert cards[bad]["is_corrupt"] is True
        assert cards[bad]["equity_usd"] is None
        assert cards[bad]["status_badge"] == "CORRUPT"

    assert cards["future_skew_book"]["issue_kind"] == "CORRUPT_TIMESTAMP"
    assert cards["empty_file_book"]["is_uninitialized"] is True
    assert cards["empty_file_book"]["is_corrupt"] is False


# ---------------------------------------------------------------------------
# 4. Exact Decimal Extraction Across Varied JSON / Multi-Sleeve / JSONL / CSV Formats
# ---------------------------------------------------------------------------
def test_exact_decimal_extraction_across_json_sleeves_tiers_jsonl_and_csv(tmp_path: Path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()

    # Format A: Multi-sleeve carry_book/summary.json (exact Decimal addition avoiding float drift!)
    (paper / "carry_book").mkdir()
    (paper / "carry_book" / "summary.json").write_text(
        json.dumps({
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=8)),
            "sleeves": {
                "CC_BX": {
                    "capital_usdc": "100000.00",
                    "nav_usdc": "100000.10",
                    "positions": {
                        "ETHFI": {"perp_qty": "-10", "status": "open"},
                        "OLD": {"perp_qty": "5", "status": "closed"},
                    },
                },
                "CC_HL": {
                    "capital_usdc": "100000.00",
                    "nav_usdc": "100000.20",
                    "positions": {
                        "HYPE": {"perp_qty": "-50", "status": "open"},
                    },
                },
            },
        }),
        encoding="utf-8",
    )

    # Format B: Multi-line JSONL with currency-formatted strings and return fraction
    (paper / "custom_momentum_alpha").mkdir()
    (paper / "custom_momentum_alpha" / "journal.jsonl").write_text(
        json.dumps({"ts_utc": _iso(FIXED_NOW - timedelta(hours=1)), "equity_usd": "$50,000.00"}) + "\n"
        + json.dumps({
            "ts_utc": _iso(FIXED_NOW - timedelta(minutes=20)),
            "equity_usd": "$51,250.35",
            "starting_capital_usd": "$50,000.00",
            "open_positions": [{"coin": "BTC", "qty": "0.5"}, {"coin": "SOL", "qty": "20"}],
        }) + "\n",
        encoding="utf-8",
    )

    # Format C: Multi-row CSV with explicit return_pct and open_positions_count
    (paper / "csv_paper_book").mkdir()
    (paper / "csv_paper_book" / "summary.csv").write_text(
        "last_updated_utc,equity_usd,pnl_usd,return_pct,open_positions_count\n"
        f"{_iso(FIXED_NOW - timedelta(hours=2))},10000.00,0.00,0.00,0\n"
        f"{_iso(FIXED_NOW - timedelta(minutes=12))},10333.33,333.33,3.3333,5\n",
        encoding="utf-8",
    )

    # Format D: Marathon multi-tier summary JSON + mtime fallback when no timestamp key exists
    (paper / "live_marathon").mkdir()
    mpath = paper / "live_marathon" / "marathon_summary.json"
    mpath.write_text(
        json.dumps({
            "tier_order": ["prime_10v_lp", "prime_dynamic_ratchet"],
            "tiers": {
                "prime_10v_lp": {"current_nav_usd_dec": "196247.83", "cum_net_pnl_usd": "-3752.17", "open_positions_count": 12},
                "prime_dynamic_ratchet": {
                    "current_nav_usd_dec": "181053.27",
                    "initial_nav_usd": "200000.00",
                    "cum_net_pnl_usd": "-18946.73",
                    "total_return_pct": "-9.4734",
                    "open_positions_count": 45,
                },
            },
        }),
        encoding="utf-8",
    )
    old_epoch = (FIXED_NOW - timedelta(days=5)).timestamp()
    os.utime(mpath, (old_epoch, old_epoch))

    # Format E: Top-level safe JSON book with component PnL derivation (realized + unrealized + funding - fees)
    (paper / "usd_rate_map.json").write_text(
        json.dumps({
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=5)),
            "starting_capital_usd": "25000.00",
            "realized_pnl_usd": "100.25",
            "unrealized_pnl_usd": "49.75",
            "accrued_funding_usd": "12.50",
            "total_fees_usd": "2.50",
            "open_positions": 1,
        }),
        encoding="utf-8",
    )

    snap = auditor.build_paper_book_health_snapshot(state_dir=paper, now_utc=FIXED_NOW)
    assert auditor.verify_snapshot_integrity(snap) is True
    assert snap["active_fleet_health"] == auditor.FLEET_HEALTH_HEALTHY_LIVE

    cards = {c["book_name"]: c for c in snap["book_cards"]}

    # Verify carry_book exact Decimal math: 100000.10 + 100000.20 = 200000.30, pnl = 0.30, ret = 0.00015 -> 0.0002%
    cb = cards["carry_book"]
    assert cb["equity_usd"] == "200000.30"
    assert cb["pnl_usd"] == "0.30"
    assert cb["return_pct"] == "0.0002"
    assert cb["open_positions_count"] == 2  # closed position excluded
    assert cb["source_file"] == "summary.json"
    assert cb["source_format"] == "json"

    # Verify JSONL extraction + fallback human title formatting
    cm = cards["custom_momentum_alpha"]
    assert cm["human_title"] == "Custom Momentum Alpha Paper Book"
    assert cm["equity_usd"] == "51250.35"
    assert cm["pnl_usd"] == "1250.35"
    assert cm["return_pct"] == "2.5007"
    assert cm["open_positions_count"] == 2
    assert cm["source_format"] == "jsonl"

    # Verify CSV extraction
    cv = cards["csv_paper_book"]
    assert cv["equity_usd"] == "10333.33"
    assert cv["pnl_usd"] == "333.33"
    assert cv["return_pct"] == "3.3333"
    assert cv["open_positions_count"] == 5
    assert cv["source_format"] == "csv"

    # Verify marathon tier extraction + mtime fallback -> HISTORICAL_ARCHIVE
    lm = cards["live_marathon"]
    assert lm["bucket"] == auditor.BUCKET_HISTORICAL_ARCHIVE
    assert lm["equity_usd"] == "181053.27"
    assert lm["pnl_usd"] == "-18946.73"
    assert lm["return_pct"] == "-9.4734"
    assert lm["open_positions_count"] == 45

    # Verify component PnL + derived equity: 100.25 + 49.75 + 12.50 - 2.50 = 160.00 -> eq 25160.00, ret 0.6400%
    ur = cards["usd_rate_map"]
    assert ur["pnl_usd"] == "160.00"
    assert ur["equity_usd"] == "25160.00"
    assert ur["return_pct"] == "0.6400"
    assert ur["open_positions_count"] == 1

    # Verify exact combined active totals: 200000.30 + 51250.35 + 10333.33 + 25160.00 = 286743.98
    assert snap["summary"]["active_equity_usd"] == "286743.98"
    assert snap["summary"]["active_pnl_usd"] == "1743.98"
    assert snap["summary"]["active_open_positions_count"] == 10


# ---------------------------------------------------------------------------
# 5. Strict Read-Only Invariant & Spy Verification (run.ps1 / .env / keys NEVER opened)
# ---------------------------------------------------------------------------
def test_strict_readonly_and_spy_proves_secrets_and_scripts_never_opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paper = tmp_path / "state" / "paper"
    book = paper / "live_edge_book"
    book.mkdir(parents=True)

    (book / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "125000.00",
            "net_pnl_usd": "25000.00",
            "return_pct": "25.00",
            "open_positions_count": 7,
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=6)),
        }),
        encoding="utf-8",
    )

    forbidden_names = [
        "run.ps1",
        ".env",
        ".env.local",
        "mainnet.env",
        "testnet.env",
        "operator.key",
        "private.pem",
        "token.txt",
        "token.json",
        "secrets.json",
        "credentials.json",
        "wallet.json",
        "signing_key.json",
        "viewers.json",
        "remote.json",
    ]
    for fname in forbidden_names:
        (paper / fname).write_text("TOP_SECRET_MUST_NEVER_BE_OPENED\n", encoding="utf-8")
        (book / fname).write_text("TOP_SECRET_MUST_NEVER_BE_OPENED\n", encoding="utf-8")

    # Also test HALT flag detection without opening HALT
    (book / "HALT").write_text("1\n", encoding="utf-8")

    before_tree = _snapshot_tree_fingerprint(tmp_path)

    opened_path_events: List[Tuple[str, str]] = []
    opened_builtin_events: List[Tuple[str, str]] = []
    orig_path_open = Path.open
    orig_builtin_open = builtins.open

    def _spy_path_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        opened_path_events.append((self.name.lower(), str(mode)))
        return orig_path_open(self, mode, *args, **kwargs)

    def _spy_builtin_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        opened_builtin_events.append((Path(str(file)).name.lower(), str(mode)))
        return orig_builtin_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_path_open)
    monkeypatch.setattr(builtins, "open", _spy_builtin_open)
    try:
        # Pass parent `state/` dir to also verify automatic resolution to `state/paper`
        snap = auditor.build_paper_book_health_snapshot(state_dir=tmp_path / "state", now_utc=FIXED_NOW)
    finally:
        monkeypatch.undo()

    after_tree = _snapshot_tree_fingerprint(tmp_path)
    assert before_tree == after_tree, "Auditor MUST NEVER create, modify, or delete any file on disk"

    assert opened_path_events == [("book_state.json", "rb")]
    all_opened = opened_path_events + opened_builtin_events
    opened_names = {name for name, _mode in all_opened}
    assert opened_names == {"book_state.json"}
    for fname in forbidden_names + ["halt"]:
        assert fname.lower() not in opened_names, f"Forbidden file was opened: {fname}"

    for _name, mode in all_opened:
        assert not any(flag in mode for flag in ("w", "a", "x", "+")), f"Non-readonly open mode: {mode}"

    assert snap["summary"]["skipped_secret_or_script_files"] >= len(forbidden_names)
    assert snap["summary"]["halted_books_count"] == 1
    assert snap["book_cards"][0]["halted"] is True
    assert snap["book_cards"][0]["status_badge"] == "HALTED"
    assert "TOP_SECRET_MUST_NEVER_BE_OPENED" not in auditor.canonical_json(snap)


# ---------------------------------------------------------------------------
# 6. Clean CI Graceful Degradation When state/paper/ Is Absent
# ---------------------------------------------------------------------------
def test_clean_ci_graceful_degradation_when_state_paper_absent(tmp_path: Path) -> None:
    missing_dir = tmp_path / "nonexistent_checkout" / "state" / "paper"
    assert not missing_dir.exists()

    snap = auditor.build_paper_book_health_snapshot(state_dir=missing_dir, now_utc=FIXED_NOW)

    assert auditor.verify_snapshot_integrity(snap) is True
    assert snap["schema"] == "apex.paper_book_health_audit.v1"
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["state_dir_exists"] is False
    assert snap["degraded_clean_ci"] is True
    assert snap["active_fleet_health"] == auditor.FLEET_HEALTH_OFFLINE_NO_BOOKS
    assert snap["summary"]["total_books_discovered"] == 0
    assert snap["summary"]["active_equity_usd"] == "0.00"
    assert snap["summary"]["active_pnl_usd"] == "0.00"
    assert snap["summary"]["active_open_positions_count"] == 0
    assert snap["bucket_counts"] == {b: 0 for b in auditor.ALL_BUCKETS}
    assert snap["book_cards"] == []
    assert any("clean ci" in b.lower() for b in snap["summary_bullets"])
    # Ensure host path of missing_dir NEVER leaks into output
    raw_json = auditor.canonical_json(snap)
    assert "nonexistent_checkout" not in raw_json

    # Also check empty existing directory -> OFFLINE_NO_BOOKS
    empty_paper = tmp_path / "empty_paper"
    empty_paper.mkdir()
    snap_empty = auditor.build_paper_book_health_snapshot(state_dir=empty_paper, now_utc=FIXED_NOW)
    assert snap_empty["state_dir_exists"] is True
    assert snap_empty["degraded_clean_ci"] is False
    assert snap_empty["active_fleet_health"] == auditor.FLEET_HEALTH_OFFLINE_NO_BOOKS
    assert auditor.verify_snapshot_integrity(snap_empty) is True


# ---------------------------------------------------------------------------
# 7. Viewer-Safe Zero-Secret / Zero-Host-Path Redaction & SHA-256 Tamper Detection
# ---------------------------------------------------------------------------
def test_viewer_safe_redaction_and_sha256_tamper_detection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paper = tmp_path / "paper"
    book = paper / "live_edge_book"
    book.mkdir(parents=True)

    # Synthetic dummy secret / address / URL / path fixtures (built dynamically to stay clearly synthetic)
    fake_evm = "0x" + "1234567890abcdef" * 2 + "12345678"
    fake_hex64 = "0x" + "ab" * 32
    fake_b58 = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
    fake_url = "https://rpc.private-node.invalid/v2/my_secret_key_99999"
    fake_ws = "wss://ws.private-node.invalid/stream?api-key=secret1234567890"
    fake_sk = "sk-live-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_bearer = "Bearer " + "ZXhhbXBsZV90b2tlbl8xMjM0NTY3ODkw"
    fake_win_path = r"C:\Users\Owner\apex-trading-system\state\mainnet\mainnet.env"
    fake_d_path = r"D:\Vault\operator_keys.txt"
    fake_unix_path = "/home/operator/.secrets/hl_key.pem"

    (book / "book_state.json").write_text(
        json.dumps({
            "nav_usd": "205000.00",
            "starting_nav_usd": "200000.00",
            "open_positions_count": 4,
            "as_of_utc": _iso(FIXED_NOW - timedelta(minutes=11)),
            "wallet": fake_evm,
            "rpc": fake_url,
            "endpoint": fake_ws,
            "note": (
                f"Connected {fake_url} evm={fake_evm} sol={fake_b58} hex={fake_hex64} "
                f"tok={fake_sk} auth={fake_bearer} win={fake_win_path} d={fake_d_path} unix={fake_unix_path}"
            ),
            "api_key": "DO_NOT_LEAK_KEY_9876543210",
            "private_key": fake_hex64,
        }),
        encoding="utf-8",
    )

    snap1 = auditor.build_paper_book_health_snapshot(state_dir=paper, now_utc=FIXED_NOW)
    snap2 = auditor.build_paper_book_health_snapshot(state_dir=paper, now_utc=FIXED_NOW)

    # Deterministic SHA-256 seal
    assert snap1["integrity_sha256"] == snap1["snapshot_sha256"]
    assert len(snap1["integrity_sha256"]) == 64
    assert snap1["integrity_sha256"] == snap2["integrity_sha256"]
    assert auditor.verify_snapshot_integrity(snap1) is True

    # Tamper detection on content, schema, or hash
    tampered = json.loads(json.dumps(snap1))
    tampered["summary"]["active_equity_usd"] = "999999.99"
    assert auditor.verify_snapshot_integrity(tampered) is False

    tampered_hash = json.loads(json.dumps(snap1))
    tampered_hash["snapshot_sha256"] = "0" * 64
    assert auditor.verify_snapshot_integrity(tampered_hash) is False

    tampered_schema = json.loads(json.dumps(snap1))
    tampered_schema["schema"] = "apex.wrong.v1"
    assert auditor.verify_snapshot_integrity(tampered_schema) is False

    # Zero raw leaks anywhere in serialized JSON
    raw = auditor.canonical_json(snap1)
    for forbidden_literal in (
        fake_evm,
        fake_hex64,
        fake_b58,
        fake_url,
        fake_ws,
        fake_sk,
        fake_bearer,
        "DO_NOT_LEAK_KEY_9876543210",
        "Users",
        "mainnet.env",
        "operator_keys.txt",
        "/home/operator",
        "private-node.invalid",
    ):
        assert forbidden_literal not in raw, f"Raw sensitive value leaked into snapshot: {forbidden_literal!r}"

    # Verify masked addresses and redaction markers are cleanly present
    notes_joined = " ".join(snap1["book_cards"][0]["notes"])
    assert "0x1234...5678" in notes_joined
    assert "[REDACTED_URL]" in notes_joined
    assert not re.search(r"https?://|wss?://", raw, re.IGNORECASE)

    # Verify sanitize_viewer_payload drops sensitive keys and redacts nested strings
    cleaned = auditor.sanitize_viewer_payload({
        "api_key": "SHOULD_BE_DROPPED",
        "private_key": fake_hex64,
        "wallet_address": fake_evm,
        "nested": {"msg": f"path {fake_win_path} url {fake_url}"},
    })
    assert "api_key" not in cleaned
    assert "private_key" not in cleaned
    assert "wallet_address" not in cleaned
    assert cleaned["nested"]["msg"] == "path <redacted-path> url [REDACTED_URL]"

    # Verify CLI --json output parses cleanly and passes integrity verification
    rc = auditor.main(["--state-dir", str(paper), "--json"])
    assert rc == 0
    cli_out = capsys.readouterr().out
    cli_snap = json.loads(cli_out)
    assert auditor.verify_snapshot_integrity(cli_snap) is True
    assert cli_snap["schema"] == auditor.SCHEMA
