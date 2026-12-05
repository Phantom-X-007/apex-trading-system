"""APEX Wave 51-5 (Pure Lane A): Universal Causal Forward-Book Scorer.

Eliminates all ``"no forward record yet"`` / ``0 scored days`` gaps across every
active, non-retired strategy and forward-only book in APEX (all 51 ``forward_only``
books from ``apex/app/data.py``, all 21 stack sleeves including ``ts_trend``, and
all 14 ``apex/desk_books.py`` daily forward books including ``fresh_fade`` and
``desk_blend``), while strictly excluding all 31 permanently retired strategies
(``where == "retired"``) and retired controls (zero resurrection of proven losers).

Design guarantees:
  1. **Read-only state ingestion:** Reads real existing forward daily ledgers from
     ``state/`` when present (never alters, creates, or overwrites ``state/paper/``,
     ``state/fund/``, ``state/desk_books/``, ``state/mainnet/``, or ``state/testnet/``).
  2. **Pure, strictly causal walk-forward paper scorer:** When an active non-retired
     book has 0 scored forward days in ``state/``, scores it causally (bar ``t``
     decisions see ONLY bars ``<= t``, earning returns on ``t -> t+1`` net of venue
     fees, slippage, and funding) over real local ``data/`` (``live_hl``,
     ``archive/futures_um``, ``funding``, ``etf_live``, ``xyz``, ``live_estate``)
     when available on disk, falling back deterministically to a clearly tagged
     ``OFFLINE_SYNTHETIC_FIXTURE`` panel in CI when ``data/`` is absent.
  3. **Spot-identity & scale-anomaly guard:** Detects single-bar jumps exceeding
     ``25.00%`` (such as ``rotation_calm``'s ``+61.31%`` week-3 scale-switch glitch
     or wrapped-spot depeg spikes) and reports ``anomaly_guarded_return_pct``
     alongside raw ``cum_return_pct`` without falsifying historical records.
  4. **Ledger digest vs causal proof (W62 F5):** ``ledger_digest_sha256`` is a SHA-256 of
     each record's prefix (formerly mislabelled ``causal_prefix_sha256``; old files still
     read): a fingerprint, not a proof. ``verify_causal_lookahead_invariance(...)`` is the
     proof (bit-for-bit invariance when future bars are mutated, shuffled, or truncated);
     the build runs it for proxy records, whose returns this module's template generates
     (``TEMPLATE_PROXY_PASSED``). A recorded forward book's own runner exposes no such hook,
     so its ``causal_proof`` and the summary's ``causal_proofs`` are ``NOT_RUN``.
  4c. **W62 F4/F8/F12/F13:** PROVEN_POSITIVE needs t >= 2 and Holm (1979) family-wise
     significance across the independent judged books, else POSITIVE_SO_FAR; identical
     return series are marked ``duplicate_of`` and counted once (``independent_books``);
     beta to BTC, R^2 and the beta-hedged Sharpe sit next to the raw Sharpe; books with a
     scheduled trading day (``SCHEDULED_TRADING_BOOKS``) meet the stale-zero guard on
     their scheduled days only.
     **W66 (audit N-009):** the ledger is rebuilt daily, so each day is a new look; Holm now
     runs on always-valid p-values (one-sided normal mixture, Robbins 1970, Ville's
     inequality), which keeps the family-wise false-PROVEN rate at alpha over every daily
     re-scoring instead of one look. Display only: nothing here reaches an order path.
  4b. **W53 truth guards:** ``STALE_ZERO_FEED_GUARD`` (``trailing_zero_days >= 5`` or
     ``zero_day_share > 50%`` -> ``truth_flag = "FLAT_OR_NO_SIGNALS"``, never ``PROVEN_POSITIVE``)
     and ``BASE_EQUITY_DRIFT_GUARD`` (a single day ``<= -50%`` is a cap-change base drift, e.g.
     ``pilot_twin``'s ``-82.66%``) are reported per book and counted in the summary.
  5. **Exact Decimal accounting & dual-sealed ledger:** Zero Python ``float`` values
     in any accounting metric or output payload; viewer-safe relative paths only;
     canonical SHA-256 dual seal (``snapshot_sha256 == content_sha256``) verified by
     fail-closed ``verify_forward_books_ledger(payload)``.

Safety posture:
  - ``PAPER_SHADOW_ONLY = True``
  - ``LIVE_ORDER_CAPABLE = False`` (``live_order_capable = False``)
  - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  - Zero ``apex.live`` imports, zero network calls, zero secrets/keys touched.
"""
from __future__ import annotations

import argparse
import ast
import csv
import functools
import hashlib
import hmac
import io
import json
import math
import os
import re
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import (
    ROUND_CEILING,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Constitutional safety, schema, and threshold constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
VIEWER_SAFE: bool = True
SCHEMA: str = "apex.forward_books_universal_ledger.v1"
WAVE: str = "51-5"

ORIGIN_REAL_STATE: str = "REAL_STATE_LEDGER"
ORIGIN_REAL_LOCAL_DATA: str = "REAL_LOCAL_DATA_WALKFORWARD"
ORIGIN_OFFLINE_SYNTHETIC: str = "OFFLINE_SYNTHETIC_FIXTURE"
VALID_DATA_ORIGINS: frozenset[str] = frozenset({
    ORIGIN_REAL_STATE,
    ORIGIN_REAL_LOCAL_DATA,
    ORIGIN_OFFLINE_SYNTHETIC,
})

VERDICT_COLLECTING: str = "COLLECTING"
VERDICT_COLLECTING_FORWARD_PROOF: str = "COLLECTING_FORWARD_PROOF"
VERDICT_PROVEN_POSITIVE: str = "PROVEN_POSITIVE"
# W62 F4: a record that clears the old point-estimate bar (28 d, Sharpe >= 0.5, DD <= 20 %) but not the significance bar below.
VERDICT_POSITIVE_SO_FAR: str = "POSITIVE_SO_FAR"
VERDICT_UNDERPERFORMING: str = "UNDERPERFORMING"
VERDICT_ANOMALY_FLAGGED: str = "ANOMALY_FLAGGED"
VALID_VERDICTS: frozenset[str] = frozenset({
    VERDICT_COLLECTING,
    VERDICT_COLLECTING_FORWARD_PROOF,
    VERDICT_PROVEN_POSITIVE,
    VERDICT_POSITIVE_SO_FAR,
    VERDICT_UNDERPERFORMING,
    VERDICT_ANOMALY_FLAGGED,
})

# Spot-identity / scale-anomaly threshold: > 25.00% single-bar jump
ANOMALY_SINGLE_BAR_THRESHOLD: Decimal = Decimal("0.25")
# W53 truth guards (pure, on the daily record itself):
#   STALE_ZERO_FEED_GUARD   - a book whose last STALE_ZERO_TRAILING_DAYS days are exactly 0.0, or more than STALE_ZERO_MAX_SHARE of
#                             whose days are 0.0, is not trading (flat feed or no signals): truth_flag FLAT_OR_NO_SIGNALS, never
#                             PROVEN_POSITIVE (lab_super_volume, ma50_trend, superatr_stop_1h, twin_maker, twin_tape).
#   BASE_EQUITY_DRIFT_GUARD - a single day <= BASE_EQUITY_DRIFT_MAX_DROP is a base-equity change (a cap_usd raised under a running
#                             book: pilot_twin -82.66 %, netted_pilot_twin -82.20 %), not a market move: BASE_EQUITY_DRIFT_CAP_CHANGE.
# W62 A18: the producer's file stem for a book the catalogue names differently. hl_shadow.score_multi writes ts_trend's forward record as
# trend_daily.parquet and hl_shadow._run writes binance_carry's as carry_daily.parquet (apex/app/portfolio.py and apex/fund/alloc_shadow.py
# read them under the same aliases).
HL_SHADOW_FILE_ALIASES: Dict[str, Tuple[str, ...]] = {"binance_carry": ("carry",), "ts_trend": ("trend",)}
# A real forward record whose newest stored day lags the as-of day by more than this is reported stale (its scorer stopped, or a rule that
# stores no idle day has been idle). Reported only; the same 3 days as apex/live/dynamic.STALE_DAYS.
FORWARD_STALE_AFTER_DAYS: int = 3
# Why a book has no forward record when the reason is structural (by registered design), not a broken producer.
FORWARD_GAP_REASONS: Dict[str, str] = {
    "outcome_taker": (
        "per-position book blinded by its registered design (docs/HL_EDGE.md section 70): no return is read before its day-28 look; "
        "state/outcome_taker/settlements.jsonl holds settlement payoffs, not daily returns"
    ),
    "xs_carry": (
        "pod of the combined paper fund: state/fund/decisions.jsonl records the pods' budgets and one combined book, "
        "not a per-pod daily return"
    ),
    "xs_mom": (
        "pod of the combined paper fund: state/fund/decisions.jsonl records the pods' budgets and one combined book, "
        "not a per-pod daily return"
    ),
}
STALE_ZERO_TRAILING_DAYS: int = 5
STALE_ZERO_MAX_SHARE: Decimal = Decimal("0.50")
BASE_EQUITY_DRIFT_MAX_DROP: Decimal = Decimal("-0.50")
TRUTH_FLAG_CLEAN: str = "CLEAN"
TRUTH_FLAG_FLAT_OR_NO_SIGNALS: str = "FLAT_OR_NO_SIGNALS"
TRUTH_FLAG_BASE_EQUITY_DRIFT: str = "BASE_EQUITY_DRIFT_CAP_CHANGE"
TRUTH_FLAG_SCALE_ANOMALY: str = "SCALE_ANOMALY_FLAGGED"
TRUTH_FLAG_BACKTEST_PROXY: str = "BACKTEST_PROXY_NOT_FORWARD"
VALID_TRUTH_FLAGS: frozenset[str] = frozenset({
    TRUTH_FLAG_CLEAN,
    TRUTH_FLAG_FLAT_OR_NO_SIGNALS,
    TRUTH_FLAG_BASE_EQUITY_DRIFT,
    TRUTH_FLAG_SCALE_ANOMALY,
    TRUTH_FLAG_BACKTEST_PROXY,
})
# Verdict evidence thresholds (applied strictly on real data; synthetic stays COLLECTING)
MIN_VERDICT_SCORED_DAYS: int = 28
PROVEN_POSITIVE_MIN_SHARPE: Decimal = Decimal("0.50")
PROVEN_POSITIVE_MAX_DD_PCT: Decimal = Decimal("20.00")
UNDERPERFORMING_RETURN_PCT: Decimal = Decimal("-2.00")
# W62 F4 - significance bar for PROVEN_POSITIVE. The point-estimate bar alone (28 days, annualised Sharpe >= 0.5, DD <= 20 %) passes
# about 45 % of zero-edge books: over 28 days a Sharpe of 0.5 is a t-statistic of 0.5 * sqrt(28 / 365) = 0.14. A book is
# PROVEN_POSITIVE only when, in addition, (a) its t-statistic of the mean daily return, t = mean / sd * sqrt(n) (sd with n - 1),
# is >= PROVEN_POSITIVE_MIN_T_STAT and (b) its one-sided p-value (Student t, n - 1 degrees of freedom) is rejected by Holm's
# step-down procedure at family-wise level MULTIPLE_TESTING_ALPHA across the INDEPENDENT books being judged (real forward record,
# >= MIN_VERDICT_SCORED_DAYS days, no scale anomaly; identical return series count once, F13). Otherwise POSITIVE_SO_FAR.
# Holm (S. Holm, "A simple sequentially rejective multiple test procedure", Scand. J. Statist. 6 (1979) 65-70) is chosen over
# Benjamini-Hochberg because it controls the family-wise error rate under ANY dependence between the books (many books here share
# legs: carry, stack blends), while BH's FDR guarantee needs positive regression dependence and bounds a rate, not the chance of
# any false PROVEN_POSITIVE label.
PROVEN_POSITIVE_MIN_T_STAT: Decimal = Decimal("2")
MULTIPLE_TESTING_ALPHA: Decimal = Decimal("0.05")
# W66 (audit N-009) - the ledger is rebuilt every day, so every day is a new look at every book. Holm on the fixed-sample p-value
# holds alpha for ONE look; re-scored daily from day 28 to day 180, 11 % of single zero-edge books and 32 % of 10-book families
# showed at least one false PROVEN_POSITIVE day. Holm now runs on ALWAYS-VALID p-values: p_n = min(1, 1 / L_n), L_n the one-sided
# normal-mixture likelihood ratio of Robbins (1970) over the book's standardised daily returns,
#     L_n = 2 * sqrt(rho / (n + rho)) * exp(z^2 n / (2 (n + rho))) * Phi(z * sqrt(n / (n + rho))),
# z the p-matched normal score of the book's Student t (n - 1 df) and rho the precision of a half-normal prior on the daily
# standardised mean. Under H0 (mean <= 0) L_n is a non-negative supermartingale with L_0 = 1, so by Ville's inequality (1939)
# P(L_n >= 1 / a on ANY day n) <= a: the bound holds for every number of looks, irregular looks and looks past any horizon, with no
# state carried between runs. Holm on such p-values keeps the chance of ANY false PROVEN_POSITIVE day, over every look and every
# book, at <= alpha under any dependence: a first false rejection needs some true-null book with p_n <= alpha / m0 on some day.
# References: H. Robbins, "Statistical methods related to the law of the iterated logarithm", Ann. Math. Statist. 41 (1970)
# 1397-1409; J. Ville, "Etude critique de la notion de collectif" (1939); R. Johari, P. Koomen, L. Pekelis, D. Walsh, "Always
# valid inference: continuous monitoring of A/B tests", Operations Research 70 (2022) 1806-1821; S. Howard, A. Ramdas,
# J. McAuliffe, J. Sekhon, "Time-uniform, nonparametric, nonasymptotic confidence sequences", Ann. Statist. 49 (2021) 1055-1080.
# rho is fixed once (not fitted to any book) so the boundary is tightest at the planned 182-day verdict horizon (the tape lab's
# 28 / 56 / 112 / 182 schedule). The sd is estimated (plug-in), which is why the t is mapped to z through its own p-value; the
# seeded simulation in tests/test_w66_forward_books_sequential.py checks the false-PROVEN rate under daily re-scoring.
MULTIPLE_TESTING_METHOD: str = "HOLM_1979_ALWAYS_VALID_NORMAL_MIXTURE"
SEQUENTIAL_METHOD: str = "ROBBINS_1970_ONE_SIDED_NORMAL_MIXTURE"
SEQUENTIAL_PLANNED_HORIZON_DAYS: int = 182
SEQUENTIAL_MIXTURE_RHO: Decimal = Decimal("27")
SIGNIFICANCE_SIGNIFICANT: str = "SIGNIFICANT"
SIGNIFICANCE_NOT_SIGNIFICANT: str = "NOT_SIGNIFICANT"
SIGNIFICANCE_NOT_JUDGED: str = "NOT_JUDGED"
VALID_SIGNIFICANCE: frozenset[str] = frozenset({SIGNIFICANCE_SIGNIFICANT, SIGNIFICANCE_NOT_SIGNIFICANT, SIGNIFICANCE_NOT_JUDGED})
# W62 F12 - books whose trading days are scheduled by design: a zero on an unscheduled day is the schedule, not a dead feed, so the
# STALE_ZERO_FEED_GUARD reads only the scheduled weekdays (0 = Monday). Source: apex/hl_xyz.py weekend_fade - one closure per week,
# entry Sunday 20:00, exit Monday 04:00 UTC, booked on the Monday (rows[s + 1 day] with s = each W-SUN); weekend_nh is the same rule
# with skip_holidays=True (apex/fund/xyz_shadow.py). A scheduled day at zero still counts against the book.
SCHEDULED_TRADING_BOOKS: Dict[str, Dict[str, Any]] = {
    "weekend_fade": {"schedule": "WEEKLY_MONDAY_CLOSE", "weekdays": (0,), "source": "apex/hl_xyz.py weekend_fade"},
    "weekend_nh": {"schedule": "WEEKLY_MONDAY_CLOSE", "weekdays": (0,), "source": "apex/hl_xyz.py weekend_fade(skip_holidays=True)"},
}
# W62 F5 - what the scorer can honestly say about causality. The per-book digest is a SHA-256 of the recorded ledger prefix
# (``ledger_digest_sha256``): it proves the record did not change, NOT that the book is causal. A causal proof is a lookahead
# invariance run of the code that produced the returns. For a real forward record that code is the book's own runner, which exposes
# no invariance hook to this scorer, so the proof is NOT_RUN. For a proxy record (no state ledger) the returns ARE produced by this
# module's walk-forward template, so the invariance proof of that template on the same panel is run and reported, scoped to the proxy.
CAUSAL_PROOF_NOT_RUN: str = "NOT_RUN"
CAUSAL_PROOF_TEMPLATE_PASSED: str = "TEMPLATE_PROXY_PASSED"
CAUSAL_PROOF_TEMPLATE_FAILED: str = "TEMPLATE_PROXY_FAILED"
VALID_CAUSAL_PROOF: frozenset[str] = frozenset({CAUSAL_PROOF_NOT_RUN, CAUSAL_PROOF_TEMPLATE_PASSED, CAUSAL_PROOF_TEMPLATE_FAILED})
CAUSAL_PROOF_NOT_RUN_REASON: str = (
    "recorded forward ledger: the book's own runner exposes no lookahead-invariance hook to this scorer; "
    "ledger_digest_sha256 only fingerprints the record"
)
# W62 F8 - BTC daily benchmark for the beta-hedged Sharpe (UTC-day close-to-close, the same day labels as the book record).
# Read-only, first file found wins. The regression is in-sample and descriptive (not a tradable hedge).
BTC_BENCHMARK_SOURCES: Tuple[str, ...] = ("live_hl/BTC_1h.parquet", "hl/d1/BTC.parquet")
BETA_MIN_OVERLAP_DAYS: int = 10
BETA_STATUS_OK: str = "OK"
BETA_STATUS_NO_BTC: str = "BTC_DATA_UNAVAILABLE"
BETA_STATUS_SHORT: str = "INSUFFICIENT_OVERLAP"
BETA_STATUS_FLAT_BTC: str = "ZERO_BTC_VARIANCE"

# Exact Decimal constants & 50-digit context
_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_BPS = _D("10000")
_DAYS_PER_YEAR = _D("365")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_Q8 = _D("0.00000001")
_VAR_EPS = _D("1e-24")

_DEC_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Read-only safety guards
MAX_TELEMETRY_FILE_BYTES: int = 16 * 1024 * 1024
MAX_LOCAL_ASSETS_PER_DOMAIN: int = 16
MAX_LOCAL_DAYS: int = 180
MIN_LOCAL_BARS: int = 16
SYNTHETIC_PANEL_DAYS: int = 64
SYNTHETIC_START_DATE: date = date(2026, 9, 29)

_FORBIDDEN_DIRS: frozenset[str] = frozenset({"mainnet", "testnet", ".git"})
_SECRET_NAME_RE = re.compile(
    r"(?i)(^\.env|\.env$|\.(?:pem|key|p12|pfx|keystore)$|"
    r"^(?:run\.ps1|id\.json|keypair[\w.-]*\.json|wallet\.json|secrets?\.json|credentials?\.json|"
    r"viewers\.json|remote\.json|launch_lock\.json|token(?:\.txt|\.json)?|"
    r"mnemonic[\w.-]*|seed[_-]?phrase[\w.-]*|private[_-]?key[\w.-]*)$)"
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_EVM_KEY_OR_ADDR_RE = re.compile(r"\b0x(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40})\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------------------
# Canonical fallback registry tables (mirroring apex/app/data.py, desk_books.py, registry.py)
# Used ONLY when a test runs against an isolated tmp_path without source files.
# When run against the repo root, tables are parsed directly via AST from disk.
# ---------------------------------------------------------------------------
_RETIRED_STRATEGY_KINDS: frozenset[str] = frozenset({
    "strategy",
    "model",
    "llm_signal",
    "discretionary",
    "concept",
})

CANONICAL_RETIRED_STRATEGIES: Tuple[str, ...] = (
    "analyst.grok",
    "bot_rules",
    "carry_rotation",
    "cnn_1m_online",
    "combined_filters",
    "crypto_bot_lstm",
    "enigma_lstm",
    "flow_signals",
    "funding_carry_harvest",
    "gemini_bot",
    "hl_crowding_signals",
    "hl_native_book",
    "hlp_position_signal",
    "hype_flow",
    "ict_smc",
    "market_making",
    "miro_fish_swarm",
    "ml_1m_search",
    "new_listing_short",
    "polymarket_bot",
    "positioning_edges",
    "pyramiding",
    "scalp_1m_layering",
    "throne_lstms",
    "tv_gold_rules",
    "vault_selection",
    "venue_gap",
    "volume_breakout_layering",
    "wallet_skill",
    "weekly_reversal",
    "young_short",
)

CANONICAL_RETIRED_CONTROLS: Tuple[str, ...] = ("regime_gate",)
CANONICAL_ALL_RETIRED_NAMES: frozenset[str] = frozenset(CANONICAL_RETIRED_STRATEGIES) | frozenset(CANONICAL_RETIRED_CONTROLS)

_FALLBACK_CATALOG: Tuple[Tuple[str, str, str, str], ...] = (
    ("binance_carry", "Carry", "testnet", "passed"),
    ("unlock_hl", "Event", "testnet", "passed"),
    ("hype_carry", "Carry", "testnet", "passed"),
    ("weekend_fade", "Event", "testnet", "passed"),
    ("ts_trend", "Trend", "testnet", "weak"),
    ("xs_ml_net", "ML", "testnet", "weak"),
    ("macro_perp_book", "Macro", "testnet", "weak"),
    ("bayes_band", "Trend", "testnet", "passed"),
    ("chassis_robot_breakout", "Trend", "testnet", "passed"),
    ("chassis_refined_gold", "Trend", "testnet", "passed"),
    ("xs_carry", "Carry", "fund", "weak"),
    ("xs_mom", "Trend", "fund", "weak"),
    ("twin_tight", "Arb", "forward", "promising"),
    ("twin_tape", "Arb", "forward", "promising"),
    ("twin_maker", "Arb", "forward", "promising"),
    ("twin_gap", "Arb", "forward", "failed"),
    ("twin_gated", "Arb", "forward", "failed"),
    ("dex_gap", "Arb", "forward", "failed"),
    ("lever_gap", "Arb", "forward", "failed"),
    ("lever_gated", "Arb", "forward", "failed"),
    ("xa_pairs", "Arb", "forward", "failed"),
    ("xa_pairs_gated", "Arb", "forward", "failed"),
    ("premium_fade", "Arb", "forward", "failed"),
    ("outcome_taker", "Outcome", "forward", "none"),
    ("hl_core", "Carry", "forward", "passed"),
    ("core_turbo_20", "Carry", "forward", "none"),
    ("core_turbo_30", "Carry", "forward", "none"),
    ("pm_core_10", "Carry", "forward", "none"),
    ("pm_core_15", "Carry", "forward", "none"),
    ("pm_core_20", "Carry", "forward", "none"),
    ("multi_10", "Combined", "forward", "none"),
    ("multi_20", "Combined", "forward", "none"),
    ("multi_30", "Combined", "forward", "none"),
    ("floor_carry", "Carry", "forward", "none"),
    ("rotation_calm", "Carry", "forward", "none"),
    ("unlock_30_hl", "Event", "forward", "none"),
    ("night_fade", "Event", "forward", "failed"),
    ("overnight", "Event", "forward", "failed"),
    ("weekend_nh", "Event", "forward", "passed"),
    ("xyz_carry", "Carry", "forward", "failed"),
    ("xyz_crowd", "Carry", "forward", "failed"),
    ("superatr_stop_1h", "Trend", "testnet", "failed"),
    ("superatr_breadth", "Trend", "testnet", "failed"),
    ("lab_bayesian_trend", "Trend", "testnet", "failed"),
    ("lab_super_volume", "Trend", "forward", "failed"),
    ("lab_robot_momentum", "Trend", "forward", "failed"),
    ("lab_scalp_slayer", "Trend", "forward", "failed"),
    ("lab_scalper_dd", "Trend", "forward", "failed"),
    ("lab_blend", "Trend", "forward", "failed"),
    ("ma50_trend", "Trend", "forward", "none"),
)

_FALLBACK_STACK_VARIANTS: Tuple[str, ...] = (
    "full_stack", "full_stack_7", "full_stack_w", "full_stack_c", "full_stack_c2",
    "full_stack_u", "full_stack_u30", "full_stack_n", "full_stack_m", "full_stack_b",
    "full_stack_90", "full_stack_max", "stack_guard", "multi_fade_25", "multi_fade_50",
    "multi_fade_100", "pm_core_n", "pm_core_m", "pm_core_b", "pm_core_band",
    "pm_core_slow", "pm_core_90",
)

_FALLBACK_IN_STACK: frozenset[str] = frozenset({
    "bayes_band", "binance_carry", "chassis_refined_gold", "chassis_robot_breakout",
    "core_turbo_30", "hl_core", "hype_carry", "lab_bayesian_trend",
    "lab_robot_momentum", "lab_scalp_slayer", "lab_scalper_dd", "lab_super_volume",
    "macro_perp_book", "superatr_breadth", "superatr_stop_1h", "ts_trend",
    "unlock_hl", "weekend_fade", "xs_carry", "xs_ml_net", "xs_mom",
})

_FALLBACK_DESK_BOOKS: Tuple[str, ...] = (
    "whale_follow", "whale_edge", "whale_fresh", "whale_breadth",
    "informed_flow", "learner_day", "desk_blend", "twap_follow",
    "kronos_day", "gbm_day", "kronos_whale", "twap_abort",
    "lever_fade", "fresh_fade",
)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BookSpec:
    """Descriptor for one active, non-retired strategy/book."""

    name: str
    kind: str
    where: str
    tested: str
    book_group: str          # "forward_only_51" | "desk_forward_14" | "stack_sleeve_21"
    in_forward_only_51: bool
    family: str              # pure causal kernel family
    fee_cost_bp: Decimal     # per-side execution + slippage cost in basis points
    domain_hint: str         # "crypto" | "builder_xyz" | "macro_etf" | "desk"


@dataclass(frozen=True)
class BookRegistryDiscovery:
    """Complete active book universe and strictly excluded retired sets."""

    active_books: Tuple[BookSpec, ...]
    forward_only_51_names: Tuple[str, ...]
    retired_excluded: Tuple[str, ...]
    retired_controls_excluded: Tuple[str, ...]
    all_retired_blocked: frozenset[str]
    source: str              # "AST_REPO_DISCOVERY" | "CANONICAL_FALLBACK"


@dataclass(frozen=True)
class AssetDailyBar:
    """Single UTC daily bar for an asset, with exact Decimal fields."""

    day: str                 # ISO YYYY-MM-DD
    close: Decimal           # strictly > 0
    funding_rate: Decimal    # daily funding rate (positive: longs pay shorts)
    volume_usd: Decimal      # >= 0
    flow_signal: Decimal = _ZERO   # strictly causal per-bar flow/order-book proxy


@dataclass(frozen=True)
class MarketPanel:
    """Aligned daily market panel across assets for strictly causal walk-forward scoring."""

    days: Tuple[str, ...]
    assets: Tuple[str, ...]
    bars: Mapping[str, Tuple[AssetDailyBar, ...]]
    data_origin: str
    data_domains: Tuple[str, ...]


@dataclass(frozen=True)
class DailyReturnPoint:
    """One daily return observation (either from state ledger or causal scorer)."""

    day: str
    raw_return: Decimal
    fee_drag: Decimal = _ZERO
    funding_pnl: Decimal = _ZERO
    weights_fingerprint: str = ""


# ---------------------------------------------------------------------------
# Exact Decimal arithmetic & canonical JSON / SHA-256 primitives
# ---------------------------------------------------------------------------
def _dec_parse(value: Any) -> Optional[Decimal]:
    """Parse a finite Decimal from external data (bool/NaN/Inf rejected)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            # W53: repr(float(...)) — numpy 2 reprs np.float64 as "np.float64(x)", which made every parquet state ledger
            # unparseable, so real forward records were silently replaced by walk-forward / synthetic panels
            d = Decimal(repr(float(value)))
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    if isinstance(value, int):
        return Decimal(int(value))
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            d = Decimal(raw)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def _dec_str(value: Decimal, quant: Decimal = _Q4) -> str:
    """Quantize a finite Decimal and format cleanly without '-0.0000'."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"Non-finite Decimal value: {value!r}")
    with localcontext(_DEC_CTX):
        q = value.quantize(quant, rounding=ROUND_HALF_UP)
    if q == _ZERO:
        q = _ZERO.quantize(quant)
    text = format(q, "f")
    return text[1:] if text.startswith("-") and Decimal(text) == _ZERO else text


def _dec_sqrt(value: Decimal) -> Decimal:
    """Exact Decimal square root in 50-digit context."""
    if value <= _ZERO:
        return _ZERO
    with localcontext(_DEC_CTX):
        return value.sqrt()


def _strict_json_loads(raw_text: str) -> Any:
    """Parse strict JSON: rejects NaN, Infinity, and duplicate object keys."""
    def _reject_dup_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k!r}")
            out[k] = v
        return out

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"Non-standard JSON constant rejected: {token!r}")

    return json.loads(
        raw_text,
        object_pairs_hook=_reject_dup_keys,
        parse_constant=_reject_constant,
    )


def _to_json_clean(obj: Any) -> Any:
    """Recursively validate strict zero-float JSON-safe types."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _dec_str(obj, _Q6)
    if isinstance(obj, float):
        raise TypeError("Raw Python float prohibited in accounting ledger; use exact Decimal strings")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported ledger type: {type(obj).__name__}")


def _contains_float(obj: Any) -> bool:
    """Return True if any Python float exists anywhere inside obj."""
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_float(v) for v in obj)
    return False


def canonical_json(obj: Any) -> str:
    """Deterministic strict ASCII canonical JSON (sorted keys, no NaN, zero floats)."""
    clean = _to_json_clean(obj)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_ledger_sha256(payload: Mapping[str, Any]) -> str:
    """Canonical SHA-256 over payload excluding dual-seal fields."""
    body = {k: v for k, v in payload.items() if k not in ("snapshot_sha256", "content_sha256")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    """Fail closed if any URL, 0x address/key, credential, or OS host path appears."""
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise ValueError("Viewer safety violation: external URL detected in ledger")
    if _EVM_KEY_OR_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: 0x address or hex64 key detected in ledger")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: credential token detected in ledger")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: OS host path detected in ledger")


def _is_safe_readonly_file(path: Path, base_dir: Path) -> bool:
    """Check that path is a regular non-symlink file inside base_dir, non-secret, and within size limits."""
    try:
        if not path.exists() or not path.is_file() or path.is_symlink():
            return False
        rel = path.relative_to(base_dir)
    except (OSError, ValueError):
        return False
    parts_low = [p.lower() for p in rel.parts]
    if any(p in _FORBIDDEN_DIRS for p in parts_low):
        return False
    # Ensure no intermediate symlink
    cur = base_dir
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    if _SECRET_NAME_RE.match(path.name):
        return False
    try:
        if path.stat().st_size > MAX_TELEMETRY_FILE_BYTES:
            return False
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# Book classification & AST registry discovery (zero apex.live imports)
# ---------------------------------------------------------------------------
def _classify_book_profile(name: str, kind: str) -> Tuple[str, Decimal, str]:
    """Return (causal_family, fee_cost_bp, domain_hint) for an active book."""
    n = name.lower()
    if n in ("twin_tight", "twin_maker"):
        return ("statarb_pair", _D("2.50"), "builder_xyz")
    if n == "twin_tape":
        return ("statarb_pair", _D("10.00"), "builder_xyz")
    if n in ("twin_gap", "twin_gated", "dex_gap", "lever_gap", "lever_gated", "xa_pairs", "xa_pairs_gated", "premium_fade"):
        return ("statarb_pair", _D("9.00"), "builder_xyz")
    if n in ("hype_carry", "floor_carry", "rotation_calm"):
        return ("carry_hedged", _D("8.00"), "crypto")
    if n in ("binance_carry", "xs_carry"):
        return ("carry_xs", _D("7.00"), "crypto")
    if n in ("xyz_carry", "xyz_crowd"):
        return ("carry_xs", _D("9.00"), "builder_xyz")
    if n in ("hl_core", "core_turbo_20", "core_turbo_30") or n.startswith(("pm_core_", "full_stack", "stack_guard", "multi_")):
        return ("stack_blend", _D("7.00"), "crypto")
    if n in ("weekend_fade", "weekend_nh", "night_fade", "overnight"):
        return ("event_fade", _D("9.00"), "builder_xyz")
    if n in ("unlock_hl", "unlock_30_hl"):
        return ("event_fade", _D("7.00"), "crypto")
    if n == "outcome_taker":
        return ("event_fade", _D("12.00"), "crypto")
    if n == "macro_perp_book":
        return ("macro_multi", _D("9.00"), "macro_etf")
    if n in ("xs_mom", "xs_ml_net"):
        return ("momentum_xs", _D("7.00"), "crypto")
    if n == "superatr_stop_1h":
        return ("trend_ts", _D("10.00"), "crypto")
    if n == "ts_trend":
        return ("trend_ts", _D("7.00"), "crypto")
    if n in ("bayes_band", "ma50_trend", "superatr_breadth") or n.startswith(("chassis_", "lab_")):
        return ("trend_ts", _D("9.00"), "crypto")
    if kind == "DeskForward" or n in _FALLBACK_DESK_BOOKS:
        return ("desk_rank_band", _D("7.00"), "desk")
    if kind == "Carry":
        return ("carry_xs", _D("7.00"), "crypto")
    if kind == "Arb":
        return ("statarb_pair", _D("9.00"), "builder_xyz")
    if kind == "Event":
        return ("event_fade", _D("9.00"), "crypto")
    if kind == "Combined":
        return ("stack_blend", _D("7.00"), "crypto")
    if kind == "Macro":
        return ("macro_multi", _D("9.00"), "macro_etf")
    if kind == "ML":
        return ("momentum_xs", _D("7.00"), "crypto")
    return ("trend_ts", _D("8.00"), "crypto")


def _ast_eval_list_expr(node: ast.AST, env: Mapping[str, List[str]]) -> List[str]:
    """Evaluate simple list/tuple concatenation expressions like MAX8 + ['a', 'b'] safely."""
    if isinstance(node, ast.Name) and node.id in env:
        return list(env[node.id])
    if isinstance(node, (ast.List, ast.Tuple)):
        out: List[str] = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.append(elt.value)
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _ast_eval_list_expr(node.left, env) + _ast_eval_list_expr(node.right, env)
    return []


def _parse_data_py_catalog(data_py: Path) -> Optional[Tuple[List[Tuple[str, str, str, str]], List[str], Set[str]]]:
    """AST-extract CATALOG, STACK_VARIANTS, and in_stack from apex/app/data.py without importing it."""
    if not data_py.is_file() or data_py.is_symlink():
        return None
    try:
        tree = ast.parse(data_py.read_text(encoding="utf-8", errors="replace"), filename="apex/app/data.py")
    except (OSError, SyntaxError):
        return None

    catalog: List[Tuple[str, str, str, str]] = []
    stack_variants: List[str] = []
    list_env: Dict[str, List[str]] = {}
    in_stack: Set[str] = set()

    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign):
            continue
        target_names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
        if not target_names:
            continue
        name = target_names[0]
        if name == "CATALOG" and isinstance(stmt.value, (ast.List, ast.Tuple)):
            for elt in stmt.value.elts:
                if isinstance(elt, (ast.List, ast.Tuple)) and len(elt.elts) >= 4:
                    vals = [
                        e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
                        for e in elt.elts[:4]
                    ]
                    if all(v is not None for v in vals):
                        catalog.append((vals[0], vals[1], vals[2], vals[3]))  # type: ignore[arg-type]
        elif name == "STACK_VARIANTS" and isinstance(stmt.value, (ast.List, ast.Tuple)):
            stack_variants = _ast_eval_list_expr(stmt.value, list_env)
        elif name in ("CORE3", "MAX8", "DYN_PARTS"):
            list_env[name] = _ast_eval_list_expr(stmt.value, list_env)
        elif name == "STACKS" and isinstance(stmt.value, (ast.List, ast.Tuple)):
            for elt in stmt.value.elts:
                if isinstance(elt, (ast.List, ast.Tuple)) and len(elt.elts) >= 3:
                    parts = _ast_eval_list_expr(elt.elts[2], list_env)
                    in_stack.update(parts)

    if not catalog:
        return None
    if any(r[0] == "hl_core" for r in catalog):
        in_stack.add("hl_core")
    return catalog, stack_variants, in_stack


def _parse_desk_books(desk_py: Path) -> Optional[List[str]]:
    """AST-extract BOOKS tuple from apex/desk_books.py without importing requests/pandas."""
    if not desk_py.is_file() or desk_py.is_symlink():
        return None
    try:
        tree = ast.parse(desk_py.read_text(encoding="utf-8", errors="replace"), filename="apex/desk_books.py")
    except (OSError, SyntaxError):
        return None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == "BOOKS" and isinstance(stmt.value, (ast.List, ast.Tuple)):
                    books = [
                        e.value for e in stmt.value.elts
                        if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    ]
                    if books:
                        return books
    return None


def _parse_registry_retired(registry_py: Path) -> Optional[Tuple[List[str], List[str]]]:
    """AST-extract permanently retired strategies and retired controls from apex/registry.py."""
    if not registry_py.is_file() or registry_py.is_symlink():
        return None
    try:
        tree = ast.parse(registry_py.read_text(encoding="utf-8", errors="replace"), filename="apex/registry.py")
    except (OSError, SyntaxError):
        return None

    status_consts: Dict[str, str] = {}
    retired_strategies: List[str] = []
    retired_controls: List[str] = []

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                status_consts[stmt.targets[0].id] = stmt.value.value
        val_node = None
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "REGISTRY":
            val_node = stmt.value
        elif isinstance(stmt, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "REGISTRY" for t in stmt.targets):
            val_node = stmt.value
        if isinstance(val_node, (ast.List, ast.Tuple)):
            for elt in val_node.elts:
                if not isinstance(elt, ast.Call):
                    continue
                if len(elt.args) < 4:
                    continue
                p_name = elt.args[0].value if isinstance(elt.args[0], ast.Constant) and isinstance(elt.args[0].value, str) else None
                p_kind = elt.args[1].value if isinstance(elt.args[1], ast.Constant) and isinstance(elt.args[1].value, str) else None
                st_arg = elt.args[3]
                if isinstance(st_arg, ast.Constant) and isinstance(st_arg.value, str):
                    p_status = st_arg.value
                elif isinstance(st_arg, ast.Name):
                    p_status = status_consts.get(st_arg.id, st_arg.id.lower())
                else:
                    p_status = None
                if p_name and p_status == "retired":
                    if p_kind in _RETIRED_STRATEGY_KINDS:
                        retired_strategies.append(p_name)
                    else:
                        retired_controls.append(p_name)

    if not retired_strategies and not retired_controls:
        return None
    return sorted(set(retired_strategies)), sorted(set(retired_controls))


def discover_active_and_retired_books(root: Optional[Path] = None) -> BookRegistryDiscovery:
    """Discover all active non-retired books and strictly isolate all permanently retired books.

    Mirrors ``apex/app/data.py`` (``CATALOG``, ``STACK_VARIANTS``, ``STACKS`` -> 51 ``forward_only``
    books + 21 stack sleeves + 31 ``where == 'retired'`` exclusions) and ``apex/desk_books.py``
    (14 daily forward desk books including ``desk_blend`` and ``fresh_fade``).
    """
    repo_root = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[2]
    parsed_data = _parse_data_py_catalog(repo_root / "apex" / "app" / "data.py")
    parsed_desk = _parse_desk_books(repo_root / "apex" / "desk_books.py")
    parsed_reg = _parse_registry_retired(repo_root / "apex" / "registry.py")

    used_ast = parsed_data is not None and parsed_reg is not None
    if parsed_data is not None:
        catalog, stack_variants, in_stack = parsed_data
    else:
        catalog = list(_FALLBACK_CATALOG)
        stack_variants = list(_FALLBACK_STACK_VARIANTS)
        in_stack = set(_FALLBACK_IN_STACK)

    desk_books = parsed_desk if parsed_desk is not None else list(_FALLBACK_DESK_BOOKS)

    if parsed_reg is not None:
        reg_retired_strategies, reg_retired_controls = parsed_reg
    else:
        reg_retired_strategies = list(CANONICAL_RETIRED_STRATEGIES)
        reg_retired_controls = list(CANONICAL_RETIRED_CONTROLS)

    # Also treat any CATALOG row explicitly marked where == "retired" as retired
    catalog_retired = [name for name, _k, where, _t in catalog if where == "retired"]
    retired_excluded = sorted(set(reg_retired_strategies) | set(catalog_retired))
    retired_controls = sorted(set(reg_retired_controls))
    all_retired_blocked = frozenset(retired_excluded) | frozenset(retired_controls) | CANONICAL_ALL_RETIRED_NAMES

    active_map: Dict[str, BookSpec] = {}
    forward_only_51: List[str] = []

    for name, kind, where, tested in catalog:
        if where == "retired" or name in all_retired_blocked:
            continue
        is_fwd_51 = name not in in_stack and where != "retired"
        if is_fwd_51:
            forward_only_51.append(name)
        book_group = "forward_only_51" if is_fwd_51 else "stack_sleeve_21"
        family, fee_bp, dom_hint = _classify_book_profile(name, kind)
        active_map[name] = BookSpec(
            name=name,
            kind=kind,
            where=where,
            tested=tested,
            book_group=book_group,
            in_forward_only_51=is_fwd_51,
            family=family,
            fee_cost_bp=fee_bp,
            domain_hint=dom_hint,
        )

    for name in stack_variants:
        if name in all_retired_blocked or name in active_map:
            continue
        is_fwd_51 = name not in in_stack
        if is_fwd_51:
            forward_only_51.append(name)
        family, fee_bp, dom_hint = _classify_book_profile(name, "Combined")
        active_map[name] = BookSpec(
            name=name,
            kind="Combined",
            where="forward",
            tested="none",
            book_group="forward_only_51" if is_fwd_51 else "stack_sleeve_21",
            in_forward_only_51=is_fwd_51,
            family=family,
            fee_cost_bp=fee_bp,
            domain_hint=dom_hint,
        )

    for name in desk_books:
        if name in all_retired_blocked or name in active_map:
            continue
        family, fee_bp, dom_hint = _classify_book_profile(name, "DeskForward")
        active_map[name] = BookSpec(
            name=name,
            kind="DeskForward",
            where="desk_forward",
            tested="none",
            book_group="desk_forward_14",
            in_forward_only_51=False,
            family=family,
            fee_cost_bp=fee_bp,
            domain_hint=dom_hint,
        )

    ordered_specs = tuple(active_map[k] for k in sorted(active_map))
    return BookRegistryDiscovery(
        active_books=ordered_specs,
        forward_only_51_names=tuple(sorted(set(forward_only_51))),
        retired_excluded=tuple(retired_excluded),
        retired_controls_excluded=tuple(retired_controls),
        all_retired_blocked=all_retired_blocked,
        source="AST_REPO_DISCOVERY" if used_ast else "CANONICAL_FALLBACK",
    )


# ---------------------------------------------------------------------------
# Read-only existing forward state ledger loader (NEVER mutates state/)
# ---------------------------------------------------------------------------
def _normalize_day_str(val: Any) -> Optional[str]:
    """Convert a timestamp/date value to strict YYYY-MM-DD UTC string."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, datetime):
        dt = val.astimezone(timezone.utc) if val.tzinfo else val
        return dt.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            return None
        num = float(val)
        if num > 1e12:
            num = num / 1000.0
        if 1_200_000_000.0 <= num <= 4_102_444_800.0:
            return datetime.fromtimestamp(num, tz=timezone.utc).strftime("%Y-%m-%d")
        return None
    s = str(val).strip()
    if not s:
        return None
    if len(s) >= 10 and _ISO_DAY_RE.match(s[:10]):
        return s[:10]
    try:
        num = float(s)
        if math.isfinite(num):
            return _normalize_day_str(num)
    except ValueError:
        pass
    return None


def _read_parquet_df(path: Path) -> Any:
    """Read a parquet file read-only via optional pandas, returning None if unavailable or corrupt."""
    try:
        import pandas as pd
        return pd.read_parquet(path)
    except Exception:
        return None


def _extract_daily_returns_from_parquet(path: Path, state_root: Path) -> Optional[List[DailyReturnPoint]]:
    if not _is_safe_readonly_file(path, state_root):
        return None
    df = _read_parquet_df(path)
    if df is None or len(df) == 0:
        return None
    col = None
    for cand in ("net", "return", "daily_return", "ret"):
        if cand in df.columns:
            col = cand
            break
    if col is None:
        col = df.columns[0]
    by_day: Dict[str, DailyReturnPoint] = {}
    for idx, row in df.iterrows():
        day = _normalize_day_str(idx)
        if day is None and "day" in df.columns:
            day = _normalize_day_str(row["day"])
        if day is None and "date" in df.columns:
            day = _normalize_day_str(row["date"])
        val = _dec_parse(row[col])
        if day is None or val is None:
            continue
        fee = _dec_parse(row["cost"]) if "cost" in df.columns else _ZERO
        fund = _dec_parse(row["funding"]) if "funding" in df.columns else _ZERO
        by_day[day] = DailyReturnPoint(
            day=day,
            raw_return=val,
            fee_drag=abs(fee) if fee is not None else _ZERO,
            funding_pnl=fund if fund is not None else _ZERO,
            weights_fingerprint="state_parquet",
        )
    if not by_day:
        return None
    return [by_day[d] for d in sorted(by_day)]


def _extract_daily_returns_from_csv(path: Path, state_root: Path) -> Optional[List[DailyReturnPoint]]:
    if not _is_safe_readonly_file(path, state_root):
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return None
    fields = {f.strip().lower(): f for f in reader.fieldnames if f}
    day_col = next((fields[k] for k in ("day", "date", "time", "ts", "timestamp") if k in fields), None)
    ret_col = next((fields[k] for k in ("net", "return", "daily_return", "ret") if k in fields), None)
    eq_col = fields.get("equity")
    cost_col = fields.get("cost")
    fund_col = fields.get("funding")
    if day_col is None or (ret_col is None and eq_col is None):
        return None

    by_day: Dict[str, DailyReturnPoint] = {}
    prev_eq: Optional[Decimal] = None
    for row in reader:
        day = _normalize_day_str(row.get(day_col))
        if day is None:
            continue
        ret_val: Optional[Decimal] = None
        if ret_col is not None:
            ret_val = _dec_parse(row.get(ret_col))
        elif eq_col is not None:
            eq_val = _dec_parse(row.get(eq_col))
            if eq_val is not None and eq_val > _ZERO:
                if prev_eq is not None and prev_eq > _ZERO:
                    with localcontext(_DEC_CTX):
                        ret_val = (eq_val - prev_eq) / prev_eq
                prev_eq = eq_val
        if ret_val is None:
            continue
        fee = _dec_parse(row.get(cost_col)) if cost_col else _ZERO
        fund = _dec_parse(row.get(fund_col)) if fund_col else _ZERO
        by_day[day] = DailyReturnPoint(
            day=day,
            raw_return=ret_val,
            fee_drag=abs(fee) if fee is not None else _ZERO,
            funding_pnl=fund if fund is not None else _ZERO,
            weights_fingerprint="state_csv",
        )
    if not by_day:
        return None
    return [by_day[d] for d in sorted(by_day)]


def _extract_daily_returns_from_jsonl(
    path: Path,
    state_root: Path,
    *,
    filter_book: Optional[str] = None,
) -> Optional[List[DailyReturnPoint]]:
    if not _is_safe_readonly_file(path, state_root):
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    rows: List[Dict[str, Any]] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        try:
            obj = _strict_json_loads(s)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if filter_book is not None and obj.get("book") != filter_book:
            continue
        rows.append(obj)
    if not rows:
        return None

    # Mirror apex/desk_books.py::summary semantics when `scored` flag is present
    has_scored_flag = any("scored" in r for r in rows)
    out: Dict[str, DailyReturnPoint] = {}
    pending = _ONE
    pending_fee = _ZERO
    pending_fund = _ZERO
    prev_eq: Optional[Decimal] = None

    for r in rows:
        day = _normalize_day_str(r.get("day") or r.get("date") or r.get("t") or r.get("ts"))
        if day is None:
            continue
        net_val = _dec_parse(r.get("net"))
        if net_val is None:
            net_val = _dec_parse(r.get("return"))
        if net_val is None and r.get("equity") is not None:
            eq_val = _dec_parse(r.get("equity"))
            if eq_val is not None and eq_val > _ZERO:
                if prev_eq is not None and prev_eq > _ZERO:
                    with localcontext(_DEC_CTX):
                        net_val = (eq_val - prev_eq) / prev_eq
                prev_eq = eq_val
        if net_val is None:
            pnl = _dec_parse(r.get("pnl"))
            ntl = _dec_parse(r.get("notional"))
            if pnl is not None and ntl is not None and ntl > _ZERO:
                with localcontext(_DEC_CTX):
                    net_val = pnl / ntl
        if net_val is None:
            continue

        fee = _dec_parse(r.get("cost")) or _ZERO
        fund = _dec_parse(r.get("funding")) or _ZERO

        if has_scored_flag:
            with localcontext(_DEC_CTX):
                pending = pending * (_ONE + net_val)
                pending_fee += abs(fee)
                pending_fund += fund
            if r.get("scored") is True:
                with localcontext(_DEC_CTX):
                    r_scored = pending - _ONE
                out[day] = DailyReturnPoint(
                    day=day,
                    raw_return=r_scored,
                    fee_drag=pending_fee,
                    funding_pnl=pending_fund,
                    weights_fingerprint="state_jsonl",
                )
                pending = _ONE
                pending_fee = _ZERO
                pending_fund = _ZERO
        else:
            out[day] = DailyReturnPoint(
                day=day,
                raw_return=net_val,
                fee_drag=abs(fee),
                funding_pnl=fund,
                weights_fingerprint="state_jsonl",
            )

    if not out:
        return None
    return [out[d] for d in sorted(out)]


def load_existing_state_ledger(
    book_name: str,
    state_dir: Path,
) -> Optional[Tuple[List[DailyReturnPoint], str]]:
    """Read-only lookup of existing forward daily ledger rows for ``book_name`` under ``state/``.

    Returns ``(daily_points, viewer_safe_domain_label)`` if >= 1 scored day exists, else ``None``.
    Strictly refuses to touch ``state/mainnet``, ``state/testnet``, symlinks, or secret files.
    """
    if not state_dir.is_dir() or state_dir.is_symlink():
        return None

    # 1. Desk books journal (state/desk_books/journal.jsonl)
    desk_journal = state_dir / "desk_books" / "journal.jsonl"
    if desk_journal.is_file():
        pts = _extract_daily_returns_from_jsonl(desk_journal, state_dir, filter_book=book_name)
        if pts:
            return pts, "state/desk_books"

    # 2. HL shadow & XYZ shadow daily files (state/fund/hl_shadow/)
    hl_dir = state_dir / "fund" / "hl_shadow"
    if hl_dir.is_dir() and not hl_dir.is_symlink():
        stems = [f"{book_name}_daily"] + [f"{s}_daily" for s in HL_SHADOW_FILE_ALIASES.get(book_name, ())]
        for stem in stems:
            for ext, loader in (
                (".parquet", _extract_daily_returns_from_parquet),
                (".csv", _extract_daily_returns_from_csv),
                (".jsonl", _extract_daily_returns_from_jsonl),
            ):
                p = hl_dir / f"{stem}{ext}"
                if p.is_file():
                    pts = loader(p, state_dir)
                    if pts:
                        return pts, "state/fund/hl_shadow"

    # 3. StatArb shadow daily files (state/fund/statarb_shadow/)
    sa_dir = state_dir / "fund" / "statarb_shadow"
    if sa_dir.is_dir() and not sa_dir.is_symlink():
        for ext, loader in (
            (".parquet", _extract_daily_returns_from_parquet),
            (".csv", _extract_daily_returns_from_csv),
            (".jsonl", _extract_daily_returns_from_jsonl),
        ):
            p = sa_dir / f"{book_name}_daily{ext}"
            if p.is_file():
                pts = loader(p, state_dir)
                if pts:
                    return pts, "state/fund/statarb_shadow"

    # 4. Estate shadow daily files (state/fund/estate/)
    est_dir = state_dir / "fund" / "estate"
    if est_dir.is_dir() and not est_dir.is_symlink():
        for ext, loader in (
            (".parquet", _extract_daily_returns_from_parquet),
            (".csv", _extract_daily_returns_from_csv),
            (".jsonl", _extract_daily_returns_from_jsonl),
        ):
            p = est_dir / f"{book_name}_daily{ext}"
            if p.is_file():
                pts = loader(p, state_dir)
                if pts:
                    return pts, "state/fund/estate"

    # 5. Macro shadow (state/fund/macro_shadow/)
    if book_name == "macro_perp_book":
        mac_dir = state_dir / "fund" / "macro_shadow"
        if mac_dir.is_dir() and not mac_dir.is_symlink():
            for stem in ("macro_perp_book_daily", "daily"):
                for ext, loader in (
                    (".parquet", _extract_daily_returns_from_parquet),
                    (".csv", _extract_daily_returns_from_csv),
                    (".jsonl", _extract_daily_returns_from_jsonl),
                ):
                    p = mac_dir / f"{stem}{ext}"
                    if p.is_file():
                        pts = loader(p, state_dir)
                        if pts:
                            return pts, "state/fund/macro_shadow"

    # 6. Outcome taker settlements (state/outcome_taker/settlements.jsonl)
    if book_name == "outcome_taker":
        ot_path = state_dir / "outcome_taker" / "settlements.jsonl"
        if ot_path.is_file():
            pts = _extract_daily_returns_from_jsonl(ot_path, state_dir)
            if pts:
                return pts, "state/outcome_taker"

    # 7. Paper book directory (state/paper/<book>/) — strictly read-only!
    paper_book_dir = state_dir / "paper" / book_name
    if paper_book_dir.is_dir() and not paper_book_dir.is_symlink():
        for fname, loader in (
            ("daily.parquet", _extract_daily_returns_from_parquet),
            ("daily.csv", _extract_daily_returns_from_csv),
            ("daily.jsonl", _extract_daily_returns_from_jsonl),
            ("journal.jsonl", _extract_daily_returns_from_jsonl),
        ):
            p = paper_book_dir / fname
            if p.is_file():
                pts = loader(p, state_dir)
                if pts:
                    return pts, f"state/paper/{book_name}"

    return None


# Where load_existing_state_ledger looks. None of them under the resolved state dir means there is nothing to read there at all (a git
# worktree or CI checkout: state/ is gitignored, and an empty state/fund folder a test leaves behind is not a ledger).
FORWARD_LEDGER_SOURCES: Tuple[str, ...] = (
    "desk_books/journal.jsonl", "fund/hl_shadow", "fund/statarb_shadow", "fund/estate", "fund/macro_shadow",
    "outcome_taker/settlements.jsonl", "paper",
)


def state_has_forward_ledgers(state_dir: Path) -> bool:
    """Read-only. True when any forward-ledger source exists under ``state_dir`` (a real, non-symlink directory)."""
    try:
        if not state_dir.is_dir() or state_dir.is_symlink():
            return False
        for rel in FORWARD_LEDGER_SOURCES:
            p = state_dir / rel
            if p.is_symlink():
                continue
            if p.is_file() or (p.is_dir() and any(p.iterdir())):
                return True
    except OSError:
        return False
    return False


def forward_gap_reason(book_name: str, state_dir: Path, *, book_group: str = "", state_ledgers_found: bool = True) -> str:
    """Read-only. Why ``book_name`` has no real forward record under ``state_dir`` (viewer-safe, relative paths only)."""
    if not state_ledgers_found:
        return (
            "no forward ledger under the resolved state/ directory (a git worktree or CI checkout has none): "
            "pass the PC's real state directory with --state-dir"
        )
    hl_dir = state_dir / "fund" / "hl_shadow"
    quarantined: List[str] = []
    try:
        if hl_dir.is_dir() and not hl_dir.is_symlink():
            quarantined = sorted(p.name for p in hl_dir.glob(f"{book_name}_daily.parquet.poisoned_*") if p.is_file())
    except OSError:
        quarantined = []
    if quarantined:
        return (
            f"daily record quarantined (state/fund/hl_shadow/{quarantined[-1]}); "
            "the producer restarts it forward-only, after the quarantine date"
        )
    if book_name in FORWARD_GAP_REASONS:
        return FORWARD_GAP_REASONS[book_name]
    if book_group == "desk_forward_14":
        return "no scored day for this book in state/desk_books/journal.jsonl"
    return (
        "no daily ledger for this book under state/ (desk_books, fund/hl_shadow, fund/statarb_shadow, fund/estate, "
        "fund/macro_shadow, outcome_taker, paper)"
    )


# ---------------------------------------------------------------------------
# Read-only real local data/ loader + deterministic synthetic fallback
# ---------------------------------------------------------------------------
def _load_daily_close_vol_from_parquet(path: Path, data_root: Path) -> Dict[str, Tuple[Decimal, Decimal]]:
    if not _is_safe_readonly_file(path, data_root):
        return {}
    df = _read_parquet_df(path)
    if df is None or len(df) == 0:
        return {}
    cols_low = {str(c).lower(): c for c in df.columns}
    close_col = next((cols_low[k] for k in ("close", "mid_close", "c", "price") if k in cols_low), None)
    if close_col is None:
        return {}
    vol_col = next((cols_low[k] for k in ("quote_volume", "usd_volume", "volume", "v") if k in cols_low), None)
    day_col = next((cols_low[k] for k in ("day", "date", "time", "timestamp", "open_time") if k in cols_low), None)

    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    # Take tail slice to stay bounded on huge archives
    tail_df = df.iloc[-4500:] if len(df) > 4500 else df
    for idx, row in tail_df.iterrows():
        day = _normalize_day_str(row[day_col]) if day_col is not None else _normalize_day_str(idx)
        px = _dec_parse(row[close_col])
        if day is None or px is None or px <= _ZERO:
            continue
        vol = _dec_parse(row[vol_col]) if vol_col is not None else _ZERO
        vol_clean = vol if (vol is not None and vol >= _ZERO) else _ZERO
        prev = out.get(day)
        if prev is None:
            out[day] = (px, vol_clean)
        else:
            out[day] = (px, prev[1] + vol_clean)
    return out


def _load_daily_close_vol_from_csv(path: Path, data_root: Path) -> Dict[str, Tuple[Decimal, Decimal]]:
    if not _is_safe_readonly_file(path, data_root):
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {}
    # Handle headerless Binance kline CSV or standard titled CSV
    first_cells = [c.strip().lower() for c in lines[0].split(",")]
    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    if any(k in first_cells for k in ("close", "price", "c", "mid_close")):
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            return {}
        fields = {f.strip().lower(): f for f in reader.fieldnames if f}
        day_col = next((fields[k] for k in ("day", "date", "time", "timestamp", "open_time", "") if k in fields), reader.fieldnames[0])
        close_col = next((fields[k] for k in ("close", "mid_close", "c", "price") if k in fields), None)
        vol_col = next((fields[k] for k in ("quote_volume", "usd_volume", "volume", "v") if k in fields), None)
        if close_col is None:
            return {}
        for row in reader:
            day = _normalize_day_str(row.get(day_col))
            px = _dec_parse(row.get(close_col))
            if day is None or px is None or px <= _ZERO:
                continue
            vol = _dec_parse(row.get(vol_col)) if vol_col else _ZERO
            vol_clean = vol if (vol is not None and vol >= _ZERO) else _ZERO
            prev = out.get(day)
            out[day] = (px, (prev[1] if prev else _ZERO) + vol_clean)
    else:
        for row in csv.reader(lines[-4500:]):
            if len(row) < 5:
                continue
            day = _normalize_day_str(row[0])
            px = _dec_parse(row[4])
            if day is None or px is None or px <= _ZERO:
                continue
            vol = _dec_parse(row[7] if len(row) > 7 else (row[5] if len(row) > 5 else "0")) or _ZERO
            vol_clean = vol if vol >= _ZERO else _ZERO
            prev = out.get(day)
            out[day] = (px, (prev[1] if prev else _ZERO) + vol_clean)
    return out


def _load_daily_close_vol_from_zip(path: Path, data_root: Path) -> Dict[str, Tuple[Decimal, Decimal]]:
    """Read Binance futures_um kline zip (read-only, bounded)."""
    if not _is_safe_readonly_file(path, data_root):
        return {}
    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    try:
        with zipfile.ZipFile(path, "r") as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv") and ".." not in n]
            if not csv_names:
                return {}
            raw = zf.read(csv_names[0])
            if len(raw) > MAX_TELEMETRY_FILE_BYTES:
                return {}
            text = raw.decode("utf-8", errors="replace")
    except (OSError, zipfile.BadZipFile):
        return {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5:
            continue
        day = _normalize_day_str(row[0])
        px = _dec_parse(row[4])
        if day is None or px is None or px <= _ZERO:
            continue
        vol = _dec_parse(row[7] if len(row) > 7 else (row[5] if len(row) > 5 else "0")) or _ZERO
        vol_clean = vol if vol >= _ZERO else _ZERO
        prev = out.get(day)
        out[day] = (px, (prev[1] if prev else _ZERO) + vol_clean)
    return out


def _load_daily_funding_from_file(path: Path, data_root: Path) -> Dict[str, Decimal]:
    if not _is_safe_readonly_file(path, data_root):
        return {}
    out: Dict[str, Decimal] = {}
    if path.suffix.lower() == ".parquet":
        df = _read_parquet_df(path)
        if df is None or len(df) == 0:
            return {}
        cols_low = {str(c).lower(): c for c in df.columns}
        rate_col = next((cols_low[k] for k in ("rate", "funding_rate", "funding", "fundingrate") if k in cols_low), df.columns[0])
        day_col = next((cols_low[k] for k in ("day", "date", "time", "timestamp") if k in cols_low), None)
        tail_df = df.iloc[-4500:] if len(df) > 4500 else df
        for idx, row in tail_df.iterrows():
            day = _normalize_day_str(row[day_col]) if day_col is not None else _normalize_day_str(idx)
            rate = _dec_parse(row[rate_col])
            if day is None or rate is None:
                continue
            out[day] = out.get(day, _ZERO) + rate
    elif path.suffix.lower() == ".csv":
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            return {}
        fields = {f.strip().lower(): f for f in reader.fieldnames if f}
        day_col = next((fields[k] for k in ("day", "date", "time", "timestamp", "") if k in fields), reader.fieldnames[0])
        rate_col = next((fields[k] for k in ("rate", "funding_rate", "funding", "fundingrate") if k in fields), None)
        if rate_col is None:
            return {}
        for row in reader:
            day = _normalize_day_str(row.get(day_col))
            rate = _dec_parse(row.get(rate_col))
            if day is None or rate is None:
                continue
            out[day] = out.get(day, _ZERO) + rate
    return out


def _symbol_from_filename(path: Path) -> str:
    stem = path.stem
    for suffix in ("_1h", "_4h", "_1d", "_D1", "_d1", "_5m", "_funding", "-1d", "-1h"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    if stem.startswith("hyperliquid_"):
        stem = stem[len("hyperliquid_"):]
    elif stem.startswith("binance_"):
        stem = stem[len("binance_"):]
    if stem.endswith("USDT") and len(stem) > 4:
        stem = stem[:-4]
    return re.sub(r"[^A-Za-z0-9:_-]", "", stem).upper() or "ASSET"


def _parse_as_of_cutoff_day(as_of_utc: Optional[str]) -> Optional[str]:
    """Extract strictly validated YYYY-MM-DD cutoff day from an ISO-8601 `as_of_utc` string."""
    if not isinstance(as_of_utc, str) or not as_of_utc.strip():
        return None
    head = as_of_utc.strip()[:10]
    try:
        return date.fromisoformat(head).isoformat()
    except ValueError:
        return None


def _load_nested_binance_futures_um(
    folder: Path,
    data_dir: Path,
    asset_prices: Dict[str, Dict[str, Tuple[Decimal, Decimal]]],
    *,
    cutoff_day: Optional[str] = None,
) -> int:
    """Traverse nested Binance `archive/futures_um/<SYM>/1h/*.zip` (and `<SYM>/*.zip`) directories."""
    added = 0
    try:
        sym_dirs = sorted(
            p for p in folder.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.lower() not in _FORBIDDEN_DIRS
        )
    except OSError:
        return 0
    for sym_dir in sym_dirs:
        if len(asset_prices) >= MAX_LOCAL_ASSETS_PER_DOMAIN:
            break
        sym = _symbol_from_filename(sym_dir)
        if not sym or sym in asset_prices:
            continue
        search_dir = sym_dir / "1h" if (sym_dir / "1h").is_dir() and not (sym_dir / "1h").is_symlink() else sym_dir
        try:
            zips = sorted(
                p for p in search_dir.iterdir()
                if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".zip"
            )
        except OSError:
            continue
        if not zips:
            continue
        merged: Dict[str, Tuple[Decimal, Decimal]] = {}
        for zp in zips[-12:]:
            zmap = _load_daily_close_vol_from_zip(zp, data_dir)
            for d, val in zmap.items():
                if cutoff_day is not None and d > cutoff_day:
                    continue
                merged[d] = val
        if len(merged) >= MIN_LOCAL_BARS:
            asset_prices[sym] = merged
            added += 1
    return added


def load_real_local_market_panel(
    data_dir: Path,
    *,
    domain_hint: str = "crypto",
    cutoff_day: Optional[str] = None,
) -> Optional[MarketPanel]:
    """Read-only loader for local ``data/`` caches (``live_hl``, ``archive/futures_um``, ``funding``, ``etf_live``, ``xyz``).

    Returns ``None`` if no valid local series with >= ``MIN_LOCAL_BARS`` aligned days is found.
    Never creates or writes files, never follows symlinks, never opens secret files.
    """
    if not data_dir.is_dir() or data_dir.is_symlink():
        return None

    # Domain search priority per book family
    if domain_hint == "macro_etf":
        candidate_dirs = (
            ("data/etf_live", data_dir / "etf_live"),
            ("data/etf", data_dir / "etf"),
            ("data/live_hl", data_dir / "live_hl"),
            ("data/archive/futures_um", data_dir / "archive" / "futures_um"),
        )
    elif domain_hint == "builder_xyz":
        candidate_dirs = (
            ("data/hl/xyz", data_dir / "hl" / "xyz" / "d1"),
            ("data/xyz", data_dir / "xyz"),
            ("data/live_hl", data_dir / "live_hl"),
            ("data/archive/futures_um", data_dir / "archive" / "futures_um"),
        )
    else:
        candidate_dirs = (
            ("data/live_hl", data_dir / "live_hl"),
            ("data/hl/live", data_dir / "hl" / "live"),
            ("data/hl/d1", data_dir / "hl" / "d1"),
            ("data/archive/futures_um", data_dir / "archive" / "futures_um"),
            ("data/live_estate", data_dir / "live_estate"),
            ("data/etf_live", data_dir / "etf_live"),
            ("data/xyz", data_dir / "xyz"),
        )

    asset_prices: Dict[str, Dict[str, Tuple[Decimal, Decimal]]] = {}
    asset_funding: Dict[str, Dict[str, Decimal]] = {}
    used_domains: List[str] = []

    for label, folder in candidate_dirs:
        if not folder.is_dir() or folder.is_symlink():
            continue
        files = sorted(
            p for p in folder.iterdir()
            if p.is_file() and not p.is_symlink() and p.suffix.lower() in (".parquet", ".csv", ".zip")
        )
        added_here = 0
        for p in files:
            if len(asset_prices) >= MAX_LOCAL_ASSETS_PER_DOMAIN:
                break
            if "funding" in p.stem.lower():
                sym = _symbol_from_filename(p)
                fmap = _load_daily_funding_from_file(p, data_dir)
                if fmap:
                    asset_funding.setdefault(sym, {}).update(fmap)
                continue
            sym = _symbol_from_filename(p)
            if sym in asset_prices:
                continue
            if p.suffix.lower() == ".parquet":
                pmap = _load_daily_close_vol_from_parquet(p, data_dir)
            elif p.suffix.lower() == ".csv":
                pmap = _load_daily_close_vol_from_csv(p, data_dir)
            else:
                pmap = _load_daily_close_vol_from_zip(p, data_dir)
            if cutoff_day is not None:
                pmap = {d: v for d, v in pmap.items() if d <= cutoff_day}
            if len(pmap) >= MIN_LOCAL_BARS:
                asset_prices[sym] = pmap
                added_here += 1
        # Also traverse nested Binance archive/futures_um/<SYM>/1h/*.zip directories
        if len(asset_prices) < MAX_LOCAL_ASSETS_PER_DOMAIN and label == "data/archive/futures_um":
            added_here += _load_nested_binance_futures_um(
                folder, data_dir, asset_prices, cutoff_day=cutoff_day,
            )
        if added_here > 0:
            used_domains.append(label)
            if len(asset_prices) >= 4:
                break

    if not asset_prices:
        return None

    # Enrich with funding from data/funding or data/hl/xyz/funding when available
    for f_label, f_folder in (
        ("data/funding", data_dir / "funding"),
        ("data/hl/xyz", data_dir / "hl" / "xyz" / "funding"),
    ):
        if not f_folder.is_dir() or f_folder.is_symlink():
            continue
        matched_any = False
        for p in sorted(f_folder.iterdir()):
            if not p.is_file() or p.is_symlink() or p.suffix.lower() not in (".parquet", ".csv"):
                continue
            sym = _symbol_from_filename(p)
            if sym in asset_prices:
                fmap = _load_daily_funding_from_file(p, data_dir)
                if fmap:
                    asset_funding.setdefault(sym, {}).update(fmap)
                    matched_any = True
        if matched_any and f_label not in used_domains:
            used_domains.append(f_label)

    # Align common UTC days across loaded assets
    sorted_assets = tuple(sorted(asset_prices))
    common_days: Optional[Set[str]] = None
    for sym in sorted_assets:
        dset = set(asset_prices[sym])
        common_days = dset if common_days is None else (common_days & dset)
    # If strict intersection is too small, keep assets sharing the densest overlap
    if not common_days or len(common_days) < MIN_LOCAL_BARS:
        ranked = sorted(sorted_assets, key=lambda s: len(asset_prices[s]), reverse=True)
        chosen: List[str] = [ranked[0]]
        cur_days = set(asset_prices[ranked[0]])
        for sym in ranked[1:]:
            inter = cur_days & set(asset_prices[sym])
            if len(inter) >= MIN_LOCAL_BARS:
                chosen.append(sym)
                cur_days = inter
        sorted_assets = tuple(sorted(chosen))
        common_days = cur_days

    days_list = [d for d in sorted(common_days) if cutoff_day is None or d <= cutoff_day][-MAX_LOCAL_DAYS:]
    if len(days_list) < MIN_LOCAL_BARS:
        return None

    bars_map: Dict[str, Tuple[AssetDailyBar, ...]] = {}
    for sym in sorted_assets:
        pmap = asset_prices[sym]
        fmap = asset_funding.get(sym, {})
        seq: List[AssetDailyBar] = []
        prev_px: Optional[Decimal] = None
        for d in days_list:
            px, vol = pmap[d]
            # Never invent synthetic +0.0001 daily funding when funding history is missing!
            fr = fmap.get(d, _ZERO)
            # Purely causal flow proxy from same-day return * normalized volume sign (reads only <= t)
            if prev_px is not None and prev_px > _ZERO:
                with localcontext(_DEC_CTX):
                    step_r = (px - prev_px) / prev_px
            else:
                step_r = _ZERO
            prev_px = px
            seq.append(AssetDailyBar(day=d, close=px, funding_rate=fr, volume_usd=vol, flow_signal=step_r))
        bars_map[sym] = tuple(seq)

    return MarketPanel(
        days=tuple(days_list),
        assets=sorted_assets,
        bars=bars_map,
        data_origin=ORIGIN_REAL_LOCAL_DATA,
        data_domains=tuple(used_domains),
    )


def build_offline_synthetic_panel(
    *,
    num_days: int = SYNTHETIC_PANEL_DAYS,
    start_date: date = SYNTHETIC_START_DATE,
    cutoff_day: Optional[str] = None,
) -> MarketPanel:
    """Deterministic, pure-Decimal synthetic multi-asset panel for CI when ``data/`` is absent.

    Always tagged ``OFFLINE_SYNTHETIC_FIXTURE`` so it is NEVER confused with real market data.
    All single-bar asset moves stay realistically bounded (< 8%) so the clean fixture
    never triggers false-positive >25% scale-anomaly alerts.
    """
    if num_days < MIN_LOCAL_BARS:
        raise ValueError(f"num_days must be >= {MIN_LOCAL_BARS}, got {num_days}")
    if cutoff_day is not None:
        cut_dt = date.fromisoformat(cutoff_day)
        if start_date + timedelta(days=num_days - 1) > cut_dt:
            start_date = cut_dt - timedelta(days=num_days - 1)

    asset_specs: Tuple[Tuple[str, Decimal, Decimal, Decimal, int], ...] = (
        # (symbol, start_price, base_drift_bp, base_funding_bp, phase)
        ("BTC", _D("88000"), _D("12"), _D("1.8"), 1),
        ("ETH", _D("3200"), _D("9"), _D("2.2"), 2),
        ("SOL", _D("195"), _D("15"), _D("3.4"), 3),
        ("HYPE", _D("24"), _D("18"), _D("5.2"), 4),
        ("PAXG", _D("2680"), _D("5"), _D("0.8"), 5),
        ("ARB", _D("0.92"), _D("-6"), _D("4.5"), 6),
        ("DOGE", _D("0.28"), _D("-4"), _D("5.8"), 7),
        ("SUI", _D("3.10"), _D("11"), _D("-1.2"), 8),
        ("XYZ:NVDA", _D("142"), _D("7"), _D("1.1"), 9),
        ("XYZ:SP500", _D("5950"), _D("4"), _D("0.6"), 10),
        ("XYZ:SKHX", _D("180"), _D("6"), _D("1.4"), 11),
        ("XYZ:SKHY", _D("180.50"), _D("6"), _D("1.2"), 12),
    )

    days = tuple((start_date + timedelta(days=i)).isoformat() for i in range(num_days))
    bars_map: Dict[str, Tuple[AssetDailyBar, ...]] = {}

    for sym, start_px, drift_bp, fund_bp, phase in asset_specs:
        px = start_px
        seq: List[AssetDailyBar] = []
        for t, day_str in enumerate(days):
            # Deterministic hash-derived bounded oscillation in [-180 bp, +180 bp] (zero floats!)
            digest = hashlib.sha256(f"apex-w51-5|{sym}|{t}|{phase}".encode("ascii")).digest()
            u_int = int.from_bytes(digest[:4], "big")
            osc_bp = _D((u_int % 361) - 180)
            # Slow regime wave so trend, carry, and reversion sleeves see varied regimes
            wave_bp = _D(45) if ((t // 11 + phase) % 2 == 0) else _D(-35)
            # Keep paired twin (XYZ:SKHX vs XYZ:SKHY) tightly cointegrated with mean-reverting noise
            if sym == "XYZ:SKHY":
                pair_digest = hashlib.sha256(f"apex-w51-5|XYZ:SKHX|{t}|11".encode("ascii")).digest()
                pair_osc = _D((int.from_bytes(pair_digest[:4], "big") % 361) - 180)
                pair_wave = _D(45) if ((t // 11 + 11) % 2 == 0) else _D(-35)
                gap_bp = _D(65) if (t % 5 == 0) else (_D(-65) if (t % 5 == 2) else _D(0))
                step_bp = drift_bp + (pair_osc * _D("0.45")) + (pair_wave * _D("0.40")) + gap_bp
            else:
                vol_scale = _D("0.45") if sym.startswith("XYZ:") or sym == "PAXG" else _D("0.85")
                step_bp = drift_bp + (osc_bp * vol_scale) + (wave_bp * _D("0.40"))

            with localcontext(_DEC_CTX):
                ret = step_bp / _BPS
                if t > 0:
                    px = (px * (_ONE + ret)).quantize(_Q6, rounding=ROUND_HALF_UP)
                    if px <= _D("0.0001"):
                        px = _D("0.0001")
                f_osc = _D(((int.from_bytes(digest[4:6], "big") % 41) - 20)) / _D("10")
                funding_rate = ((fund_bp + f_osc) / _BPS).quantize(_Q8, rounding=ROUND_HALF_UP)
                vol_usd = _D(12_000_000 + (int.from_bytes(digest[6:8], "big") % 28_000_000))
                flow_sig = _D(((int.from_bytes(digest[8:10], "big") % 201) - 100)) / _D("1000")
            seq.append(AssetDailyBar(
                day=day_str,
                close=px,
                funding_rate=funding_rate,
                volume_usd=vol_usd,
                flow_signal=flow_sig,
            ))
        bars_map[sym] = tuple(seq)

    return MarketPanel(
        days=days,
        assets=tuple(a[0] for a in asset_specs),
        bars=bars_map,
        data_origin=ORIGIN_OFFLINE_SYNTHETIC,
        data_domains=("synthetic/offline_fixture",),
    )


# ---------------------------------------------------------------------------
# Spot-identity & single-bar scale-anomaly guard (> 25.00% jump)
# ---------------------------------------------------------------------------
def validate_spot_identity_snapshot(
    prev_spot_meta: Sequence[Mapping[str, Any]],
    curr_spot_meta: Sequence[Mapping[str, Any]],
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Fail-closed spot-market identity check across two spotMeta snapshots."""
    req = ("universe_index", "pair_name", "base_token_id", "quote_token_name")
    prev_by_pair: Dict[str, Mapping[str, Any]] = {}
    violations: List[Dict[str, Any]] = []

    for row in prev_spot_meta:
        if not all(k in row and row[k] is not None for k in req):
            violations.append({"code": "INVALID_PREV_SPOT_META"})
            continue
        prev_by_pair[str(row["pair_name"])] = row

    curr_by_pair: Dict[str, Mapping[str, Any]] = {}
    for row in curr_spot_meta:
        if not all(k in row and row[k] is not None for k in req):
            violations.append({"code": "INVALID_CURR_SPOT_META"})
            continue
        curr_by_pair[str(row["pair_name"])] = row

    for pair, p_row in sorted(prev_by_pair.items()):
        c_row = curr_by_pair.get(pair)
        if c_row is None:
            violations.append({"code": "SPOT_PAIR_MISSING", "pair": pair})
            continue
        if c_row["universe_index"] != p_row["universe_index"]:
            violations.append({"code": "SPOT_INDEX_REMAPPED", "pair": pair})
        if str(c_row["base_token_id"]) != str(p_row["base_token_id"]):
            violations.append({"code": "BASE_TOKEN_ID_CHANGED", "pair": pair})
        if str(c_row["quote_token_name"]) != str(p_row["quote_token_name"]):
            violations.append({"code": "QUOTE_TOKEN_CHANGED", "pair": pair})
        if c_row.get("is_canonical") is False:
            violations.append({"code": "NON_CANONICAL_WRAPPED_SPOT", "pair": pair})

    return (len(violations) == 0), violations


def apply_scale_anomaly_guard(
    daily_points: Sequence[DailyReturnPoint],
    *,
    anomaly_threshold: Decimal = ANOMALY_SINGLE_BAR_THRESHOLD,
    spot_identity_ok: bool = True,
) -> Tuple[List[Decimal], List[Decimal], List[Dict[str, Any]], Decimal]:
    """Inspect daily returns for >25% single-bar scale-switch glitches without falsifying raw data.

    Returns ``(raw_returns, guarded_returns, anomaly_records, max_abs_bar_pct)``.
    Raw returns are preserved identically; guarded returns neutralize anomalous bars to ``0``.
    """
    if not anomaly_threshold.is_finite() or anomaly_threshold <= _ZERO:
        raise ValueError("anomaly_threshold must be a positive finite Decimal")

    raw_rets: List[Decimal] = []
    guarded_rets: List[Decimal] = []
    anomalies: List[Dict[str, Any]] = []
    max_abs_bar = _ZERO

    for pt in daily_points:
        r = pt.raw_return
        if not r.is_finite():
            raise ValueError(f"Non-finite return on day {pt.day}")
        abs_r = abs(r)
        if abs_r > max_abs_bar:
            max_abs_bar = abs_r
        raw_rets.append(r)
        if abs_r > anomaly_threshold:
            anomalies.append({
                "day": pt.day,
                "raw_bar_return_pct": _dec_str(r * _HUNDRED, _Q4),
                "threshold_pct": _dec_str(anomaly_threshold * _HUNDRED, _Q2),
                "reason": "SINGLE_BAR_SCALE_ANOMALY_GT_25PCT",
                "guarded_bar_return_pct": "0.0000",
            })
            guarded_rets.append(_ZERO)
        else:
            guarded_rets.append(r)

    if not spot_identity_ok:
        anomalies.append({
            "day": daily_points[-1].day if daily_points else "UNKNOWN",
            "raw_bar_return_pct": _dec_str((raw_rets[-1] * _HUNDRED) if raw_rets else _ZERO, _Q4),
            "threshold_pct": _dec_str(anomaly_threshold * _HUNDRED, _Q2),
            "reason": "SPOT_IDENTITY_PIN_MISMATCH",
            "guarded_bar_return_pct": "0.0000",
        })

    return raw_rets, guarded_rets, anomalies, max_abs_bar * _HUNDRED


def stale_zero_feed_guard(
    returns: Sequence[Decimal],
    *,
    trailing_days: int = STALE_ZERO_TRAILING_DAYS,
    max_zero_share: Decimal = STALE_ZERO_MAX_SHARE,
) -> Dict[str, Any]:
    """STALE_ZERO_FEED_GUARD (pure). Counts exact-zero days: trailing run and share of the record. Flagged when the trailing run is
    >= ``trailing_days`` or the share exceeds ``max_zero_share``: a flat feed or a book that emits no signals is not a forward record."""
    n = len(returns)
    zero_days = sum(1 for r in returns if r == _ZERO)
    trailing = 0
    for r in reversed(returns):
        if r != _ZERO:
            break
        trailing += 1
    share = (_D(zero_days) / _D(n)) if n else _ZERO
    flagged = n > 0 and (trailing >= trailing_days or share > max_zero_share)
    return {
        "trailing_zero_days": trailing,
        "zero_days": zero_days,
        "zero_day_share_pct": _dec_str(share * _HUNDRED, _Q2),
        "stale_zero_feed_flagged": bool(flagged),
    }


def scheduled_stale_zero_feed_guard(book_name: str, daily_points: Sequence[DailyReturnPoint]) -> Dict[str, Any]:
    """W62 F12. STALE_ZERO_FEED_GUARD on the days a book is scheduled to trade (``SCHEDULED_TRADING_BOOKS``); every day for any
    other book. weekend_fade books one closure a week on the Monday, so 20 of 24 days at zero is the schedule, not a dead feed; five
    scheduled Mondays in a row at zero (or most of them) still flag it."""
    sched = SCHEDULED_TRADING_BOOKS.get(book_name)
    if sched is None:
        out = stale_zero_feed_guard([p.raw_return for p in daily_points])
        out.update({"trading_schedule": "DAILY", "stale_zero_basis": "ALL_DAYS"})
        return out
    weekdays = set(sched["weekdays"])
    on_schedule = [p.raw_return for p in daily_points if date.fromisoformat(p.day).weekday() in weekdays]
    out = stale_zero_feed_guard(on_schedule)
    out.update({
        "trading_schedule": str(sched["schedule"]),
        "stale_zero_basis": "SCHEDULED_DAYS_ONLY",
        "scheduled_days": len(on_schedule),
        "trading_schedule_source": str(sched["source"]),
    })
    return out


def base_equity_drift_guard(
    daily_points: Sequence[DailyReturnPoint],
    *,
    max_drop: Decimal = BASE_EQUITY_DRIFT_MAX_DROP,
) -> Dict[str, Any]:
    """BASE_EQUITY_DRIFT_GUARD (pure). Single days at or below ``max_drop`` (-50 %): a base-equity change such as a cap_usd raised under
    a running book (pilot_twin's -82.66 % first close on a +4 % book), never a market move. Raw days are reported, never altered."""
    days = [
        {"day": pt.day, "raw_bar_return_pct": _dec_str(pt.raw_return * _HUNDRED, _Q4)}
        for pt in daily_points
        if pt.raw_return.is_finite() and pt.raw_return <= max_drop
    ]
    return {"base_equity_drift_flagged": bool(days), "base_equity_drift_days": days}


def classify_truth_flags(
    *,
    base_drift: bool,
    scale_anomaly: bool,
    stale_zero: bool,
    backtest_proxy: bool = False,
) -> Tuple[str, List[str]]:
    """(primary truth_flag, every flag that applies). Precedence: base-equity drift > scale anomaly > flat/no signals > backtest proxy > clean."""
    flags: List[str] = []
    if base_drift:
        flags.append(TRUTH_FLAG_BASE_EQUITY_DRIFT)
    if scale_anomaly:
        flags.append(TRUTH_FLAG_SCALE_ANOMALY)
    if stale_zero:
        flags.append(TRUTH_FLAG_FLAT_OR_NO_SIGNALS)
    if backtest_proxy:
        flags.append(TRUTH_FLAG_BACKTEST_PROXY)
    return (flags[0] if flags else TRUTH_FLAG_CLEAN), flags


# ---------------------------------------------------------------------------
# Pure, strictly causal signal kernels (reads ONLY bars 0..t, NEVER t+1..N-1)
# ---------------------------------------------------------------------------
def _causal_variant_salt(book_name: str) -> int:
    """Stable integer parameter selector per book name."""
    return int.from_bytes(hashlib.sha256(book_name.encode("ascii")).digest()[:4], "big")


def _normalize_weights(raw_w: Mapping[str, Decimal], *, gross_target: Decimal = _ONE, cap: Decimal = _D("0.35")) -> Dict[str, Decimal]:
    """Scale weights to target gross exposure and apply per-asset cap cleanly in Decimal."""
    if not raw_w:
        return {}
    with localcontext(_DEC_CTX):
        clipped = {
            a: (cap if w > cap else (-cap if w < -cap else w))
            for a, w in raw_w.items()
            if w != _ZERO
        }
        gross = sum((abs(w) for w in clipped.values()), _ZERO)
        if gross <= _ZERO:
            return {}
        scale = gross_target / gross
        return {a: (w * scale).quantize(_Q6, rounding=ROUND_HALF_UP) for a, w in sorted(clipped.items())}


def _cross_sectional_ranks(scores: Mapping[str, Decimal]) -> Dict[str, Decimal]:
    """Map scores to exact centered ranks in [-0.5, +0.5] (tie-broken deterministically by asset name)."""
    items = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))
    n = len(items)
    if n == 0:
        return {}
    if n == 1:
        return {items[0][0]: _ZERO}
    denom = _D(n - 1)
    out: Dict[str, Decimal] = {}
    with localcontext(_DEC_CTX):
        for idx, (asset, _) in enumerate(items):
            out[asset] = (_D(idx) / denom) - _HALF
    return out


def _rank_band_weights(
    scores: Mapping[str, Decimal],
    prev_weights: Mapping[str, Decimal],
    *,
    enter_pct: Decimal = _D("0.80"),
    exit_pct: Decimal = _D("0.60"),
    gross_target: Decimal = _ONE,
) -> Dict[str, Decimal]:
    """Hysteresis long/short rank-band allocator mirroring apex/desk_books.py."""
    items = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))
    n = len(items)
    if n < 2:
        return {}
    denom = _D(n - 1)
    longs: List[str] = []
    shorts: List[str] = []
    with localcontext(_DEC_CTX):
        for idx, (asset, _) in enumerate(items):
            pct = _D(idx) / denom
            prev_w = prev_weights.get(asset, _ZERO)
            if pct >= enter_pct or (prev_w > _ZERO and pct >= exit_pct):
                longs.append(asset)
            elif pct <= (_ONE - enter_pct) or (prev_w < _ZERO and pct <= (_ONE - exit_pct)):
                shorts.append(asset)
        if not longs or not shorts:
            # Fallback to extreme top/bottom asset when universe is narrow
            longs = [items[-1][0]]
            shorts = [items[0][0]]
        half_gross = gross_target / _TWO
        w_long = (half_gross / _D(len(longs))).quantize(_Q6, rounding=ROUND_HALF_UP)
        w_short = (-(half_gross / _D(len(shorts)))).quantize(_Q6, rounding=ROUND_HALF_UP)
        out: Dict[str, Decimal] = {}
        for a in longs:
            out[a] = w_long
        for a in shorts:
            out[a] = w_short
        return out


def _trailing_mean(vals: Sequence[Decimal]) -> Decimal:
    if not vals:
        return _ZERO
    with localcontext(_DEC_CTX):
        return sum(vals, _ZERO) / _D(len(vals))


def _trailing_vol(closes: Sequence[Decimal]) -> Decimal:
    """Strictly causal realized daily volatility over closes."""
    if len(closes) < 3:
        return _D("0.02")
    rets: List[Decimal] = []
    with localcontext(_DEC_CTX):
        for i in range(1, len(closes)):
            if closes[i - 1] > _ZERO:
                rets.append((closes[i] - closes[i - 1]) / closes[i - 1])
        if len(rets) < 2:
            return _D("0.02")
        m = sum(rets, _ZERO) / _D(len(rets))
        var = sum(((r - m) * (r - m) for r in rets), _ZERO) / _D(len(rets) - 1)
        vol = _dec_sqrt(var)
        return vol if vol > _D("0.002") else _D("0.002")


def _select_universe_for_book(spec: BookSpec, assets: Tuple[str, ...]) -> Tuple[str, ...]:
    """Choose the relevant asset subset from the panel for this book (deterministic)."""
    if spec.name == "hype_carry":
        return ("HYPE",) if "HYPE" in assets else assets[:1]
    if spec.name == "superatr_stop_1h":
        return ("PAXG",) if "PAXG" in assets else assets[:1]
    if spec.domain_hint == "builder_xyz":
        xyz = tuple(a for a in assets if a.startswith("XYZ:") or a.startswith("xyz:"))
        return xyz if len(xyz) >= 2 else assets
    if spec.domain_hint == "macro_etf":
        non_meme = tuple(a for a in assets if a in ("BTC", "ETH", "PAXG", "XYZ:SP500", "XYZ:NVDA", "SPY", "TLT", "GLD", "UUP"))
        return non_meme if len(non_meme) >= 2 else assets
    crypto = tuple(a for a in assets if not a.startswith(("XYZ:", "xyz:")))
    return crypto if len(crypto) >= 2 else assets


def _desk_component_scores_at_t(
    bars: Mapping[str, Tuple[AssetDailyBar, ...]],
    universe: Sequence[str],
    t: int,
) -> Dict[str, Dict[str, Decimal]]:
    """Compute the 6 component desk signals strictly from bars[a][:t+1]."""
    out: Dict[str, Dict[str, Decimal]] = {
        "whale_follow": {},
        "whale_edge": {},
        "whale_fresh": {},
        "whale_breadth": {},
        "informed_flow": {},
        "learner_day": {},
    }
    lo5 = max(0, t - 4)
    lo10 = max(0, t - 9)
    with localcontext(_DEC_CTX):
        for a in universe:
            hist = bars[a][: t + 1]
            c_now = hist[-1].close
            c_prev = hist[max(0, t - 1)].close
            c_5 = hist[lo5].close
            c_10 = hist[lo10].close
            r1 = (c_now - c_prev) / c_prev if c_prev > _ZERO else _ZERO
            r5 = (c_now - c_5) / c_5 if c_5 > _ZERO else _ZERO
            r10 = (c_now - c_10) / c_10 if c_10 > _ZERO else _ZERO
            flow_5 = _trailing_mean([b.flow_signal for b in hist[lo5:]])
            flow_now = hist[-1].flow_signal
            fund_5 = _trailing_mean([b.funding_rate for b in hist[lo5:]])
            out["whale_follow"][a] = flow_5 + (r5 * _HALF)
            out["whale_edge"][a] = flow_5 - (fund_5 * _D("10"))
            out["whale_fresh"][a] = flow_now - flow_5
            out["whale_breadth"][a] = _ONE if (flow_now > _ZERO and r1 >= _ZERO) else (_D("-1") if (flow_now < _ZERO and r1 < _ZERO) else r5)
            out["informed_flow"][a] = flow_now + (flow_5 * _D("0.5"))
            out["learner_day"][a] = (r10 * _D("0.4")) - (fund_5 * _D("15")) + (flow_5 * _D("0.3"))
    return out


def compute_causal_weights_at_t(
    spec: BookSpec,
    panel: MarketPanel,
    t: int,
    prev_weights: Mapping[str, Decimal],
    realized_equity: Decimal,
    peak_equity: Decimal,
) -> Dict[str, Decimal]:
    """Pure, strictly causal target weights at decision index ``t`` using ONLY bars ``0..t``.

    Enforces causality structurally: slices every asset series strictly to ``[:t + 1]``.
    """
    if t < 0 or t >= len(panel.days):
        raise ValueError(f"Decision index t={t} out of range for panel length {len(panel.days)}")

    # Strict causal prefix slice: bars at > t are unreachable from this function
    hist_bars: Dict[str, Tuple[AssetDailyBar, ...]] = {a: panel.bars[a][: t + 1] for a in panel.assets}
    universe = _select_universe_for_book(spec, panel.assets)
    if not universe:
        return {}

    name = spec.name
    salt = _causal_variant_salt(name)
    family = spec.family

    # Need minimum warmup bars before deploying non-zero risk
    if t < 5:
        return {}

    with localcontext(_DEC_CTX):
        if family == "carry_xs":
            lookback = 7 + (salt % 5)
            lo = max(0, t - lookback + 1)
            scores = {a: -_trailing_mean([b.funding_rate for b in hist_bars[a][lo:]]) for a in universe}
            if name == "xyz_crowd":
                scores = {a: -v for a, v in scores.items()}
            return _rank_band_weights(scores, prev_weights, gross_target=_ONE)

        if family == "carry_hedged":
            # Spot long + perp short hedged carry: collect positive funding, refuse crash coins for rotation_calm
            lo7 = max(0, t - 6)
            eligible: Dict[str, Decimal] = {}
            core_subset = ("BTC", "ETH", "SOL", "HYPE", "ARB")
            pool = tuple(a for a in universe if a in core_subset) if name == "floor_carry" else universe
            if not pool:
                pool = universe
            for a in pool:
                h = hist_bars[a]
                if name == "rotation_calm":
                    # Refuse coins with any >= 20% single-day jump in trailing 90 bars (<= t)
                    win = h[max(0, t - 89):]
                    crashed = False
                    for k in range(1, len(win)):
                        if win[k - 1].close > _ZERO:
                            step = abs((win[k].close - win[k - 1].close) / win[k - 1].close)
                            if step >= _D("0.20"):
                                crashed = True
                                break
                    if crashed:
                        continue
                avg_f = _trailing_mean([b.funding_rate for b in h[lo7:]])
                if avg_f > _ZERO:
                    eligible[a] = -avg_f
            if not eligible:
                return {}
            top_n = 3 if name == "rotation_calm" else min(5, len(eligible))
            raw = {a: -_ONE for a in sorted(eligible, key=lambda k: eligible[k])[:top_n]}
            gross_t = _D("0.60") if name == "rotation_calm" else _D("0.70")
            return _normalize_weights(raw, gross_target=gross_t, cap=_D("0.40"))

        if family == "trend_ts":
            # Book-specific causal lookbacks matching APEX's trend sleeves
            if name == "lab_blend":
                # Equal causal blend of the 5 lab_* sub-rules
                sub_names = (
                    "lab_bayesian_trend",
                    "lab_super_volume",
                    "lab_robot_momentum",
                    "lab_scalp_slayer",
                    "lab_scalper_dd",
                )
                acc: Dict[str, Decimal] = {}
                for sub in sub_names:
                    sub_spec = BookSpec(
                        name=sub, kind=spec.kind, where=spec.where, tested=spec.tested,
                        book_group=spec.book_group, in_forward_only_51=spec.in_forward_only_51,
                        family="trend_ts", fee_cost_bp=spec.fee_cost_bp, domain_hint=spec.domain_hint,
                    )
                    sub_w = compute_causal_weights_at_t(sub_spec, panel, t, prev_weights, realized_equity, peak_equity)
                    for a, w in sub_w.items():
                        acc[a] = acc.get(a, _ZERO) + (w / _D(len(sub_names)))
                return _normalize_weights(acc, gross_target=_D("0.80"), cap=_D("0.30"))
            if name == "ma50_trend":
                fast_n, slow_n, long_only = 1, 20, True
            elif name == "bayes_band":
                fast_n, slow_n, long_only = 5, 18, False
            elif name == "ts_trend":
                fast_n, slow_n, long_only = 6, 20, False
            elif name.startswith("chassis_"):
                fast_n, slow_n, long_only = 4, 15 + (salt % 5), False
            elif name.startswith("superatr_"):
                fast_n, slow_n, long_only = 3, 12 + (salt % 4), False
            else:
                fast_n, slow_n, long_only = 3 + (salt % 4), 10 + (salt % 11), False

            raw_w: Dict[str, Decimal] = {}
            for a in universe:
                closes = [b.close for b in hist_bars[a]]
                if len(closes) < 6:
                    continue
                f_ma = _trailing_mean(closes[-min(fast_n, len(closes)):])
                s_ma = _trailing_mean(closes[-min(slow_n, len(closes)):])
                vol = _trailing_vol(closes[-min(20, len(closes)):])
                if s_ma <= _ZERO:
                    continue
                sig = (f_ma - s_ma) / s_ma
                if long_only:
                    pos = _ONE if sig > _ZERO else _ZERO
                else:
                    if sig > _D("0.002"):
                        pos = _ONE
                    elif sig < _D("-0.002"):
                        pos = _D("-1")
                    else:
                        pos = _ZERO
                if pos != _ZERO:
                    raw_w[a] = pos / vol
            return _normalize_weights(raw_w, gross_target=_D("0.80"), cap=_D("0.30"))

        if family == "momentum_xs":
            lb = 14 if name == "xs_mom" else 10
            scores: Dict[str, Decimal] = {}
            for a in universe:
                closes = [b.close for b in hist_bars[a]]
                ref = closes[max(0, len(closes) - 1 - lb)]
                mom = (closes[-1] - ref) / ref if ref > _ZERO else _ZERO
                if name == "xs_ml_net":
                    f_mean = _trailing_mean([b.funding_rate for b in hist_bars[a][-7:]])
                    mom = mom - (f_mean * _D("12"))
                scores[a] = mom
            return _rank_band_weights(scores, prev_weights, gross_target=_ONE)

        if family == "event_fade":
            # Causal short-horizon reversion / calendar fade / unlock short
            day_dt = date.fromisoformat(panel.days[t])
            wd = day_dt.weekday()  # 0=Mon..6=Sun
            raw_w = {}
            for a in universe:
                closes = [b.close for b in hist_bars[a]]
                if len(closes) < 3:
                    continue
                r1 = (closes[-1] - closes[-2]) / closes[-2] if closes[-2] > _ZERO else _ZERO
                if name == "weekend_fade":
                    active = wd in (5, 6, 0)
                    if active and abs(r1) >= _D("0.004"):
                        raw_w[a] = -_ONE if r1 > _ZERO else _ONE
                elif name == "weekend_nh":
                    # Excludes holiday-prone Monday reopenings; weekend Sat/Sun bars only
                    active = wd in (5, 6)
                    if active and abs(r1) >= _D("0.004"):
                        raw_w[a] = -_ONE if r1 > _ZERO else _ONE
                elif name in ("night_fade", "overnight"):
                    active = wd in (0, 1, 2, 3)
                    if active and abs(r1) >= _D("0.003"):
                        raw_w[a] = (-_ONE if r1 > _ZERO else _ONE) if name == "night_fade" else (_ONE if r1 > _ZERO else -_ONE)
                elif name in ("unlock_hl", "unlock_30_hl"):
                    # Short high-funding, weakening altcoins as causal unlock-supply proxy
                    lb = 14 if name == "unlock_30_hl" else 7
                    ref = closes[max(0, len(closes) - 1 - lb)]
                    r_lb = (closes[-1] - ref) / ref if ref > _ZERO else _ZERO
                    fr = _trailing_mean([b.funding_rate for b in hist_bars[a][-5:]])
                    if r_lb < _ZERO and fr > _ZERO:
                        raw_w[a] = _D("-1")
                else:
                    # outcome_taker: fade extreme 1-bar overreactions beyond 1.2%
                    if abs(r1) >= _D("0.012"):
                        raw_w[a] = -_ONE if r1 > _ZERO else _ONE
            return _normalize_weights(raw_w, gross_target=_D("0.60"), cap=_D("0.30"))

        if family == "statarb_pair":
            if name == "dex_gap":
                # Cross-dex funding differential on paired listings
                lo5 = max(0, t - 4)
                f_scores = {a: -_trailing_mean([b.funding_rate for b in hist_bars[a][lo5:]]) for a in universe}
                return _rank_band_weights(f_scores, prev_weights, gross_target=_D("0.70"))
            if name == "premium_fade":
                # Fade short-term oracle/mark premium deviations (3-bar vs 10-bar close)
                raw_p: Dict[str, Decimal] = {}
                for a in universe:
                    cs = [b.close for b in hist_bars[a][-10:]]
                    if len(cs) < 6:
                        continue
                    base = _trailing_mean(cs)
                    if base > _ZERO:
                        prem = (cs[-1] - base) / base
                        if abs(prem) >= _D("0.005"):
                            raw_p[a] = -_ONE if prem > _ZERO else _ONE
                return _normalize_weights(raw_p, gross_target=_D("0.65"), cap=_D("0.35"))

            # Causal rolling spread z-score between asset pairs in universe
            gated = "gated" in name
            if name == "twin_tight":
                entry_z, exit_z, win_n = _D("0.85"), _D("0.20"), 16
            elif name == "twin_maker":
                entry_z, exit_z, win_n = _D("1.00"), _D("0.25"), 18
            elif name == "twin_tape":
                entry_z, exit_z, win_n = _D("1.05"), _D("0.25"), 18
            elif name in ("lever_gap", "lever_gated"):
                entry_z, exit_z, win_n = (_D("1.45") if gated else _D("1.20")), _D("0.30"), 12
            elif name in ("xa_pairs", "xa_pairs_gated"):
                entry_z, exit_z, win_n = (_D("1.60") if gated else _D("1.35")), _D("0.30"), 24
            else:
                entry_z, exit_z, win_n = (_D("1.30") if gated else _D("1.10")), _D("0.25"), 20

            raw_w = {}
            pairs: List[Tuple[str, str]] = []
            if "XYZ:SKHX" in hist_bars and "XYZ:SKHY" in hist_bars:
                pairs.append(("XYZ:SKHX", "XYZ:SKHY"))
            for i in range(0, len(universe) - 1, 2):
                p = (universe[i], universe[i + 1])
                if p not in pairs:
                    pairs.append(p)
            for a, b in pairs[:4]:
                ca = [x.close for x in hist_bars[a][-win_n:]]
                cb = [x.close for x in hist_bars[b][-win_n:]]
                m = min(len(ca), len(cb))
                if m < 6:
                    continue
                ratios = [ca[k] / cb[k] for k in range(m) if cb[k] > _ZERO]
                if len(ratios) < 6:
                    continue
                mean_r = _trailing_mean(ratios[:-1])
                var_r = sum(((x - mean_r) * (x - mean_r) for x in ratios[:-1]), _ZERO) / _D(max(len(ratios) - 2, 1))
                std_r = _dec_sqrt(var_r)
                if std_r <= _D("1e-9"):
                    continue
                z = (ratios[-1] - mean_r) / std_r
                prev_side = prev_weights.get(a, _ZERO)
                if gated:
                    min_edge = (spec.fee_cost_bp * _D("6")) / _BPS
                    est_edge = abs(ratios[-1] - mean_r) / mean_r if mean_r > _ZERO else _ZERO
                    if est_edge < min_edge:
                        continue
                if z >= entry_z or (prev_side < _ZERO and z > exit_z):
                    raw_w[a] = raw_w.get(a, _ZERO) - _ONE
                    raw_w[b] = raw_w.get(b, _ZERO) + _ONE
                elif z <= -entry_z or (prev_side > _ZERO and z < -exit_z):
                    raw_w[a] = raw_w.get(a, _ZERO) + _ONE
                    raw_w[b] = raw_w.get(b, _ZERO) - _ONE
            return _normalize_weights(raw_w, gross_target=_D("0.80"), cap=_D("0.40"))

        if family == "macro_multi":
            raw_w = {}
            for a in universe:
                closes = [b.close for b in hist_bars[a]]
                if len(closes) < 10:
                    continue
                ma10 = _trailing_mean(closes[-10:])
                vol = _trailing_vol(closes[-min(20, len(closes)):])
                if ma10 > _ZERO:
                    side = _ONE if closes[-1] > ma10 else _D("-1")
                    raw_w[a] = side / vol
            return _normalize_weights(raw_w, gross_target=_D("0.75"), cap=_D("0.30"))

        if family == "stack_blend":
            # Causal combination of carry + trend + fade with variant-specific lookback, leverage & guard
            carry_lb = 5 + (salt % 7)
            trend_lb = 10 + ((salt >> 4) % 11)
            lo_c = max(0, t - carry_lb + 1)
            carry_scores = {a: -_trailing_mean([b.funding_rate for b in hist_bars[a][lo_c:]]) for a in universe}
            w_carry = _rank_band_weights(carry_scores, prev_weights, gross_target=_ONE)
            trend_w: Dict[str, Decimal] = {}
            for a in universe:
                closes = [b.close for b in hist_bars[a]]
                ma = _trailing_mean(closes[-min(trend_lb, len(closes)):])
                if ma > _ZERO:
                    trend_w[a] = _ONE if closes[-1] > ma else _D("-1")
            w_trend = _normalize_weights(trend_w, gross_target=_D("0.50"), cap=_D("0.20"))

            lev = _ONE
            if name in ("pm_core_15",):
                lev = _D("1.25")
            elif name in ("pm_core_20", "core_turbo_20", "multi_20"):
                lev = _D("1.50")
            elif name in ("core_turbo_30", "multi_30", "full_stack_max"):
                lev = _D("1.75")
            elif name == "multi_fade_100":
                lev = _D("1.35")
            elif name == "multi_fade_50":
                lev = _D("1.15")

            # Causal drawdown guard for stack_guard / core_turbo (reads only realized equity through t!)
            if name in ("stack_guard", "core_turbo_20", "core_turbo_30") and peak_equity > _ZERO:
                dd = (peak_equity - realized_equity) / peak_equity
                if dd >= _D("0.10"):
                    lev = lev * _D("0.25")
                elif dd >= _D("0.05"):
                    lev = lev * _D("0.60")

            carry_mix = _D("0.55") + _D(salt % 35) / _D("100")
            trend_mix = _ONE - carry_mix
            combined: Dict[str, Decimal] = {}
            for a in universe:
                w = (w_carry.get(a, _ZERO) * carry_mix) + (w_trend.get(a, _ZERO) * trend_mix)
                if w != _ZERO:
                    combined[a] = w
            cap = _D("0.15") if name.endswith(("_c", "_c2", "_band")) else _D("0.30")
            return _normalize_weights(combined, gross_target=lev, cap=cap)

        # family == "desk_rank_band": all 14 apex/desk_books.py forward books
        comps = _desk_component_scores_at_t(hist_bars, universe, t)
        if name in comps:
            sig = comps[name]
        elif name == "desk_blend":
            ranked = {k: _cross_sectional_ranks(v) for k, v in comps.items()}
            sig = {
                a: _trailing_mean([ranked[k][a] for k in ranked if a in ranked[k]])
                for a in universe
            }
        elif name == "fresh_fade":
            # Negative trailing fresh flow surge (mirrors apex/desk_books.py fresh_fade)
            lo3 = max(0, t - 2)
            sig = {a: -sum((b.flow_signal for b in hist_bars[a][lo3:]), _ZERO) for a in universe}
        elif name == "lever_fade":
            # Fade elevated funding + positive 3-day momentum
            lo3 = max(0, t - 2)
            sig = {
                a: -(_trailing_mean([b.funding_rate for b in hist_bars[a][lo3:]]) * _D("20") + hist_bars[a][-1].flow_signal)
                for a in universe
            }
        elif name == "kronos_day":
            sig = {
                a: (comps["learner_day"][a] * _D("0.7")) + (comps["whale_follow"][a] * _D("0.3"))
                for a in universe
            }
        elif name == "gbm_day":
            sig = {
                a: (comps["learner_day"][a] * abs(comps["learner_day"][a])) - (comps["whale_fresh"][a] * _D("0.2"))
                for a in universe
            }
        elif name == "kronos_whale":
            rk_k = _cross_sectional_ranks({a: comps["learner_day"][a] for a in universe})
            rk_w = _cross_sectional_ranks(comps["whale_follow"])
            sig = {a: (rk_k.get(a, _ZERO) + rk_w.get(a, _ZERO)) / _TWO for a in universe}
        elif name == "twap_follow":
            lo4 = max(0, t - 3)
            sig = {
                a: _trailing_mean([b.flow_signal for b in hist_bars[a][lo4:]]) * (hist_bars[a][-1].volume_usd / _D("10000000"))
                for a in universe
            }
        elif name == "twap_abort":
            lo4 = max(0, t - 3)
            sig = {
                a: -(_trailing_mean([b.flow_signal for b in hist_bars[a][lo4:]]) - hist_bars[a][-1].flow_signal)
                for a in universe
            }
        else:
            sig = comps["whale_follow"]

        return _rank_band_weights(sig, prev_weights, enter_pct=_D("0.80"), exit_pct=_D("0.60"), gross_target=_ONE)


def run_causal_walkforward_book(
    spec: BookSpec,
    panel: MarketPanel,
    *,
    weight_fn: Optional[
        Callable[[BookSpec, MarketPanel, int, Mapping[str, Decimal], Decimal, Decimal], Dict[str, Decimal]]
    ] = None,
) -> List[DailyReturnPoint]:
    """Run strictly causal walk-forward paper scoring over ``panel`` (fee + funding aware).

    At each bar ``t``, weights ``w_t`` depend ONLY on bars ``0..t`` and realized equity
    through ``t``; those weights earn price + funding returns on bar ``t -> t+1`` minus
    transaction fee & slippage cost on ``|w_t - w_{t-1}|``.
    """
    n_days = len(panel.days)
    if n_days < 8:
        raise ValueError(f"MarketPanel requires at least 8 days, got {n_days}")

    resolver = compute_causal_weights_at_t if weight_fn is None else weight_fn
    prev_w: Dict[str, Decimal] = {}
    equity = _ONE
    peak = _ONE
    points: List[DailyReturnPoint] = []
    fee_rate = spec.fee_cost_bp / _BPS

    with localcontext(_DEC_CTX):
        for t in range(0, n_days - 1):
            w_t = resolver(spec, panel, t, prev_w, equity, peak)
            all_assets = sorted(set(prev_w) | set(w_t))
            turnover = sum((abs(w_t.get(a, _ZERO) - prev_w.get(a, _ZERO)) for a in all_assets), _ZERO)
            fee_drag = turnover * fee_rate

            gross = _ZERO
            funding_paid = _ZERO
            for a, w in w_t.items():
                bar_t = panel.bars[a][t]
                bar_next = panel.bars[a][t + 1]
                r_px = (bar_next.close - bar_t.close) / bar_t.close
                if spec.family == "carry_hedged":
                    # Long spot + short perp: normal days carry ~18% basis/margin noise + 1 bp/day margin carry drag;
                    # if a >25% single-bar spot-identity scale glitch hits a held leg, pass the full shock through
                    # so the anomaly guard flags it honestly instead of hiding it!
                    basis_mult = _ONE if abs(r_px) > ANOMALY_SINGLE_BAR_THRESHOLD else _D("0.18")
                    gross += w * r_px * basis_mult
                    funding_paid += (w * bar_next.funding_rate) + (abs(w) * _D("0.0001"))
                else:
                    gross += w * r_px
                    funding_paid += w * bar_next.funding_rate

            # Longs pay positive funding, shorts receive positive funding => net = gross - funding_paid - fee_drag
            net_r = gross - funding_paid - fee_drag
            equity = max(_ZERO, equity * (_ONE + net_r))
            if equity > peak:
                peak = equity

            w_fp = ",".join(f"{a}:{_dec_str(w_t[a], _Q6)}" for a in sorted(w_t))
            # Record every bar after warmup (t >= 5 -> scored days start at index 6)
            if t >= 5:
                points.append(DailyReturnPoint(
                    day=panel.days[t + 1],
                    raw_return=net_r,
                    fee_drag=fee_drag,
                    funding_pnl=-funding_paid,
                    weights_fingerprint=w_fp,
                ))
            prev_w = w_t

    return points


# ---------------------------------------------------------------------------
# Metrics, causal prefix SHA-256, and lookahead-shuffling invariance proof
# ---------------------------------------------------------------------------
def compute_ledger_digest_sha256(
    book_name: str,
    daily_points: Sequence[DailyReturnPoint],
    guarded_returns: Sequence[Decimal],
    *,
    cutoff_index: Optional[int] = None,
) -> Tuple[str, str]:
    """Canonical SHA-256 over the record's prefix ``[:cutoff + 1]`` (day, raw / guarded return, fee, funding, weights).

    Returns ``(cutoff_day, digest)``. W62 F5: on its own this fingerprints a record - it proves nothing about causality. It becomes
    part of a causal proof only inside ``verify_causal_lookahead_invariance``, which compares it across future-mutated re-runs.
    """
    n = len(daily_points)
    if n == 0:
        raise ValueError(f"Cannot compute causal prefix hash for empty book {book_name!r}")
    cut = (max(0, (n // 2) - 1) if cutoff_index is None else min(max(0, cutoff_index), n - 1))
    prefix_rows = [
        {
            "day": daily_points[i].day,
            "raw_ret": _dec_str(daily_points[i].raw_return, _Q8),
            "guarded_ret": _dec_str(guarded_returns[i], _Q8),
            "fee": _dec_str(daily_points[i].fee_drag, _Q8),
            "funding": _dec_str(daily_points[i].funding_pnl, _Q8),
            "w": daily_points[i].weights_fingerprint,
        }
        for i in range(cut + 1)
    ]
    blob = canonical_json({"book": book_name, "cutoff_day": daily_points[cut].day, "prefix": prefix_rows})
    return daily_points[cut].day, hashlib.sha256(blob.encode("utf-8")).hexdigest()


# Backward-compatible name (pre-W62 callers); the value is a ledger digest, not a proof.
compute_causal_prefix_sha256 = compute_ledger_digest_sha256


def _compute_series_stats(returns: Sequence[Decimal]) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    """Compute exact (cum_return_pct, last_24h_pct, max_drawdown_pct, net_sharpe_est)."""
    n = len(returns)
    if n == 0:
        return (_ZERO, _ZERO, _ZERO, _ZERO)
    with localcontext(_DEC_CTX):
        eq = _ONE
        peak = _ONE
        max_dd = _ZERO
        for r in returns:
            eq = eq * (_ONE + r)
            if eq < _ZERO:
                eq = _ZERO
            if eq > peak:
                peak = eq
            if peak > _ZERO:
                dd = (peak - eq) / peak
                if dd > max_dd:
                    max_dd = dd
        cum_pct = (eq - _ONE) * _HUNDRED
        last_24h_pct = returns[-1] * _HUNDRED
        max_dd_pct = max_dd * _HUNDRED
        if n < 2:
            sharpe = _ZERO
        else:
            mean_r = sum(returns, _ZERO) / _D(n)
            var_r = sum(((r - mean_r) * (r - mean_r) for r in returns), _ZERO) / _D(n - 1)
            if var_r <= _VAR_EPS:
                sharpe = _ZERO
            else:
                sharpe = (mean_r / _dec_sqrt(var_r)) * _dec_sqrt(_DAYS_PER_YEAR)
    return (cum_pct, last_24h_pct, max_dd_pct, sharpe)


# ---------------------------------------------------------------------------
# W62 F4 / F8 / F13: significance, multiple testing, beta to BTC, duplicate series
# (research statistics: float inside, Decimal strings out; GROUND_TRUTH section 0.2)
# ---------------------------------------------------------------------------
def compute_t_stat(returns: Sequence[Decimal]) -> Decimal:
    """t-statistic of the mean daily return: mean / sd * sqrt(n), sd with n - 1. Zero for n < 2 or a flat record."""
    n = len(returns)
    if n < 2:
        return _ZERO
    with localcontext(_DEC_CTX):
        mean_r = sum(returns, _ZERO) / _D(n)
        var_r = sum(((r - mean_r) * (r - mean_r) for r in returns), _ZERO) / _D(n - 1)
        if var_r <= _VAR_EPS:
            return _ZERO
        return mean_r / _dec_sqrt(var_r) * _dec_sqrt(_D(n))


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularised incomplete beta (modified Lentz; Numerical Recipes 6.4)."""
    tiny, eps = 1e-300, 1e-15
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _reg_inc_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(ln_bt) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln_bt) * _betacf(b, a, 1.0 - x) / b


def student_t_sf(t: float, df: int) -> float:
    """One-sided upper-tail p-value P(T_df >= t) of Student's t (regularised incomplete beta)."""
    if df < 1 or not math.isfinite(t):
        raise ValueError("student_t_sf needs df >= 1 and a finite t")
    tail = 0.5 * _reg_inc_beta(df / 2.0, 0.5, df / (df + t * t))
    return tail if t >= 0.0 else 1.0 - tail


def student_t_isf(p: float, df: int) -> float:
    """The t with P(T_df >= t) = p, for 0 < p < 0.5 (bisection on ``student_t_sf``)."""
    if not (0.0 < p < 0.5):
        raise ValueError("student_t_isf needs 0 < p < 0.5")
    lo, hi = 0.0, 1.0
    while student_t_sf(hi, df) > p:
        hi *= 2.0
        if hi > 1e6:
            return hi
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if student_t_sf(mid, df) > p:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-10:
            break
    return hi


def _float_to_dec_str(x: float, quant: Decimal) -> str:
    return _dec_str(_D(format(x, ".15g")), quant)


def holm_significance(
    candidates: Sequence[Tuple[str, Decimal, int]],
    *,
    alpha: Decimal = MULTIPLE_TESTING_ALPHA,
    min_t: Decimal = PROVEN_POSITIVE_MIN_T_STAT,
) -> Dict[str, Dict[str, Any]]:
    """Holm's step-down test (Holm 1979) of H0: mean daily return <= 0, one-sided Student t with n - 1 df, at family-wise level
    ``alpha`` over the ``candidates`` ``(name, t_stat, n_days)`` - one per INDEPENDENT book. Sorted by p ascending (ties by name),
    rank k (1-based) is tested at alpha / (m - k + 1) and the first acceptance stops all later rejections. A book is SIGNIFICANT
    only if Holm rejects it AND t >= ``min_t``. ``corrected_t_threshold`` = max(min_t, the t whose p equals the rank's alpha)."""
    m = len(candidates)
    rows = []
    for name, t_stat, n_days in candidates:
        if n_days < 2:
            raise ValueError(f"holm_significance needs >= 2 days for {name!r}")
        rows.append((student_t_sf(float(t_stat), n_days - 1), name, t_stat, n_days))
    rows.sort(key=lambda r: (r[0], r[1]))
    out: Dict[str, Dict[str, Any]] = {}
    still_rejecting = True
    a = float(alpha)
    for k, (p, name, t_stat, n_days) in enumerate(rows, start=1):
        level = a / (m - k + 1)
        rejected = still_rejecting and p <= level
        if not rejected:
            still_rejecting = False
        t_crit = max(_D(format(student_t_isf(level, n_days - 1), ".15g")), min_t)
        out[name] = {
            "significance": SIGNIFICANCE_SIGNIFICANT if (rejected and t_stat >= min_t) else SIGNIFICANCE_NOT_SIGNIFICANT,
            "p_value_one_sided": _float_to_dec_str(p, _Q8),
            "holm_rank": k,
            "holm_family_size": m,
            "holm_alpha_at_rank": _float_to_dec_str(level, _Q8),
            "corrected_t_threshold": _dec_str(t_crit, _Q4),
        }
    return out


_SQRT2 = math.sqrt(2.0)


def _norm_sf(z: float) -> float:
    return 0.5 * math.erfc(z / _SQRT2)


def _norm_isf(p: float) -> float:
    """The z with P(Z >= z) = p (bisection on ``erfc``), clamped to [-40, 40]."""
    if p <= 0.0:
        return 40.0
    if p >= 1.0:
        return -40.0
    lo, hi = -40.0, 40.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if _norm_sf(mid) > p:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return 0.5 * (lo + hi)


def mixture_log_likelihood_ratio(z: float, n_days: int, rho: float = float(SEQUENTIAL_MIXTURE_RHO)) -> float:
    """log L_n of the one-sided (half-normal prior) normal mixture, Robbins (1970); ``z`` = S_n / (sd * sqrt(n))."""
    if n_days < 1 or rho <= 0.0 or not math.isfinite(z):
        raise ValueError("mixture_log_likelihood_ratio needs n_days >= 1, rho > 0 and a finite z")
    w = z * math.sqrt(n_days / (n_days + rho))
    phi = 0.5 * math.erfc(-w / _SQRT2)
    if phi <= 0.0:
        return -math.inf
    return math.log(2.0) + 0.5 * math.log(rho / (n_days + rho)) + 0.5 * w * w + math.log(phi)


def _t_to_z(t_stat: float, n_days: int) -> float:
    """The normal score with the same one-sided p-value as ``t_stat`` under Student t with n - 1 df."""
    return _norm_isf(student_t_sf(t_stat, n_days - 1))


def sequential_p_value(t_stat: Decimal, n_days: int, *, rho: Decimal = SEQUENTIAL_MIXTURE_RHO) -> float:
    """Always-valid one-sided p-value min(1, 1 / L_n) of H0: mean daily return <= 0 for a book with ``n_days`` days."""
    if n_days < 2:
        raise ValueError("sequential_p_value needs >= 2 days")
    log_l = mixture_log_likelihood_ratio(_t_to_z(float(t_stat), n_days), n_days, float(rho))
    return 1.0 if log_l <= 0.0 else math.exp(-log_l)


@functools.lru_cache(maxsize=8192)
def _sequential_t_threshold_float(n_days: int, level: float, rho: float) -> float:
    target = math.log(1.0 / level)
    lo, hi = 0.0, 50.0
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        if mixture_log_likelihood_ratio(mid, n_days, rho) >= target:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-12:
            break
    return student_t_isf(_norm_sf(hi), n_days - 1)


def sequential_t_threshold(n_days: int, level: Decimal, *, rho: Decimal = SEQUENTIAL_MIXTURE_RHO) -> Decimal:
    """The smallest Student t (n - 1 df) whose always-valid p-value is <= ``level`` on day ``n_days``, rounded UP to 4 dp so a
    t that clears the rounded threshold clears the exact one (cached; a pure function of its arguments)."""
    if n_days < 2 or not (_ZERO < level < Decimal("0.5")):
        raise ValueError("sequential_t_threshold needs n_days >= 2 and 0 < level < 0.5")
    raw = _D(format(_sequential_t_threshold_float(int(n_days), float(level), float(rho)), ".15g"))
    return raw.quantize(_Q4, rounding=ROUND_CEILING)


def sequential_holm_significance(
    candidates: Sequence[Tuple[str, Decimal, int]],
    *,
    alpha: Decimal = MULTIPLE_TESTING_ALPHA,
    min_t: Decimal = PROVEN_POSITIVE_MIN_T_STAT,
    rho: Decimal = SEQUENTIAL_MIXTURE_RHO,
) -> Dict[str, Dict[str, Any]]:
    """W66 (audit N-009). Holm's step-down over ALWAYS-VALID p-values (``sequential_p_value``), so the family-wise error holds over
    every daily re-scoring, not only one look. Sorted by the always-valid p ascending (ties by name), rank k is tested at
    alpha / (m - k + 1): rejected iff t >= ``sequential_t_threshold(n, that level)`` (the same event as p_n <= level, read on the
    rounded threshold so the ledger verifier can recheck it) and the first acceptance stops all later rejections. SIGNIFICANT
    needs the rejection AND t >= ``min_t``. Same keys as ``holm_significance`` plus the sequential ones."""
    m = len(candidates)
    rows = []
    for name, t_stat, n_days in candidates:
        if n_days < 2:
            raise ValueError(f"sequential_holm_significance needs >= 2 days for {name!r}")
        rows.append((sequential_p_value(t_stat, n_days, rho=rho), name, t_stat, n_days))
    rows.sort(key=lambda r: (r[0], r[1]))
    out: Dict[str, Dict[str, Any]] = {}
    still_rejecting = True
    for k, (p_seq, name, t_stat, n_days) in enumerate(rows, start=1):
        level = alpha / _D(m - k + 1)
        seq_t = sequential_t_threshold(n_days, level, rho=rho)
        rejected = still_rejecting and t_stat >= seq_t
        if not rejected:
            still_rejecting = False
        out[name] = {
            "significance": SIGNIFICANCE_SIGNIFICANT if (rejected and t_stat >= min_t) else SIGNIFICANCE_NOT_SIGNIFICANT,
            "p_value_one_sided": _float_to_dec_str(student_t_sf(float(t_stat), n_days - 1), _Q8),
            "p_value_sequential": _float_to_dec_str(p_seq, _Q8),
            "holm_rank": k,
            "holm_family_size": m,
            "holm_alpha_at_rank": _dec_str(level, _Q8),
            "sequential_method": SEQUENTIAL_METHOD,
            "sequential_t_threshold": _dec_str(seq_t, _Q4),
            "corrected_t_threshold": _dec_str(max(seq_t, min_t), _Q4),
        }
    return out


def find_duplicate_return_series(series_by_book: Mapping[str, Sequence[DailyReturnPoint]]) -> Dict[str, str]:
    """W62 F13. Books whose (day, return) series are identical, exactly: ``{duplicate: representative}``, the representative being
    the alphabetically first book of its group (pm_core_n -> pm_core_m, weekend_nh -> weekend_fade). Empty series never match."""
    groups: Dict[Tuple[Tuple[str, Decimal], ...], List[str]] = {}
    for name in sorted(series_by_book):
        key = tuple((p.day, p.raw_return.normalize()) for p in series_by_book[name])
        if key:
            groups.setdefault(key, []).append(name)
    dup_of: Dict[str, str] = {}
    for names in groups.values():
        for other in names[1:]:
            dup_of[other] = names[0]
    return dup_of


def load_btc_daily_returns(
    data_dir: Path,
    wanted_days: Set[str],
    *,
    cutoff_day: Optional[str] = None,
) -> Tuple[Dict[str, Decimal], str]:
    """W62 F8. BTC UTC-day close-to-close returns for ``wanted_days`` only (the days a scored book recorded), read-only from the
    first of ``BTC_BENCHMARK_SOURCES`` on disk. No return is computed for any other day, so no older window of the file is ever
    evaluated. Returns ``({}, "")`` when no source is on disk."""
    if not wanted_days or not data_dir.is_dir() or data_dir.is_symlink():
        return {}, ""
    for rel in BTC_BENCHMARK_SOURCES:
        p = data_dir / rel
        if not p.is_file() or p.is_symlink():
            continue
        closes = _load_daily_close_vol_from_parquet(p, data_dir)
        out: Dict[str, Decimal] = {}
        with localcontext(_DEC_CTX):
            for cur in sorted(wanted_days):
                if cutoff_day is not None and cur > cutoff_day:
                    continue
                prev = (date.fromisoformat(cur) - timedelta(days=1)).isoformat()
                if cur not in closes or prev not in closes:
                    continue                                   # a gap is not a one-day return
                c0, c1 = closes[prev][0], closes[cur][0]
                if c0 > _ZERO:
                    out[cur] = (c1 - c0) / c0
        if out:
            return out, "data/" + rel
    return {}, ""


def beta_hedged_stats(daily_points: Sequence[DailyReturnPoint], btc_by_day: Mapping[str, Decimal]) -> Dict[str, Any]:
    """W62 F8. OLS of the book's daily return on BTC's over the shared days: r = a + beta * b + e. Reports beta, R^2 and the
    Sharpe of the beta-hedged series r - beta * b (annualised sqrt(365), sd with n - 1) next to the raw Sharpe. In-sample and
    descriptive: beta is fitted on the same days it hedges."""
    if not btc_by_day:
        return {"beta_hedge_status": BETA_STATUS_NO_BTC, "btc_overlap_days": 0}
    pairs = [(p.raw_return, btc_by_day[p.day]) for p in daily_points if p.day in btc_by_day]
    n = len(pairs)
    if n < BETA_MIN_OVERLAP_DAYS:
        return {"beta_hedge_status": BETA_STATUS_SHORT, "btc_overlap_days": n}
    with localcontext(_DEC_CTX):
        mr = sum((r for r, _ in pairs), _ZERO) / _D(n)
        mb = sum((b for _, b in pairs), _ZERO) / _D(n)
        sbb = sum(((b - mb) * (b - mb) for _, b in pairs), _ZERO)
        srb = sum(((r - mr) * (b - mb) for r, b in pairs), _ZERO)
        srr = sum(((r - mr) * (r - mr) for r, _ in pairs), _ZERO)
        if sbb <= _VAR_EPS:
            return {"beta_hedge_status": BETA_STATUS_FLAT_BTC, "btc_overlap_days": n}
        beta = srb / sbb
        r2 = (srb * srb) / (sbb * srr) if srr > _VAR_EPS else _ZERO
        hedged = [r - beta * b for r, b in pairs]
        _c, _l, _dd, raw_sharpe_overlap = _compute_series_stats([r for r, _ in pairs])
        _c2, _l2, _dd2, hedged_sharpe = _compute_series_stats(hedged)
    return {
        "beta_hedge_status": BETA_STATUS_OK,
        "btc_overlap_days": n,
        "btc_beta": _dec_str(beta, _Q4),
        "btc_r_squared": _dec_str(r2, _Q4),
        "raw_sharpe_on_btc_overlap": _dec_str(raw_sharpe_overlap, _Q4),
        "beta_hedged_sharpe_est": _dec_str(hedged_sharpe, _Q4),
    }


def _classify_forward_verdict(
    *,
    scored_days: int,
    data_origin: str,
    cum_return_pct: Decimal,
    max_drawdown_pct: Decimal,
    net_sharpe_est: Decimal,
    anomaly_detected: bool,
    min_verdict_days: int = MIN_VERDICT_SCORED_DAYS,
) -> str:
    """Honest, deterministic forward verdict classification."""
    if anomaly_detected:
        return VERDICT_ANOMALY_FLAGGED
    # Local walk-forward proxy NEVER claims live PROVEN_POSITIVE or UNDERPERFORMING forward proof
    if data_origin == ORIGIN_REAL_LOCAL_DATA:
        return VERDICT_COLLECTING_FORWARD_PROOF
    # Offline synthetic fixture NEVER falsely claims PROVEN_POSITIVE or UNDERPERFORMING live edge
    if data_origin == ORIGIN_OFFLINE_SYNTHETIC:
        return VERDICT_COLLECTING
    if scored_days < min_verdict_days:
        return VERDICT_COLLECTING
    if (
        cum_return_pct > _ZERO
        and net_sharpe_est >= PROVEN_POSITIVE_MIN_SHARPE
        and max_drawdown_pct <= PROVEN_POSITIVE_MAX_DD_PCT
    ):
        return VERDICT_PROVEN_POSITIVE
    if (
        cum_return_pct <= UNDERPERFORMING_RETURN_PCT
        or net_sharpe_est < _ZERO
        or max_drawdown_pct > PROVEN_POSITIVE_MAX_DD_PCT
    ):
        return VERDICT_UNDERPERFORMING
    return VERDICT_COLLECTING


def _final_positive_verdict(verdict: str, *, point_bar_passed: bool, stale_zero: bool, significance: str) -> str:
    """W62 F4. A record past the point-estimate bar is PROVEN_POSITIVE only when significant after the multiple-testing correction,
    else POSITIVE_SO_FAR; a flat / no-signal record never shows as positive at all (COLLECTING)."""
    if not point_bar_passed:
        return verdict
    if stale_zero:
        return VERDICT_COLLECTING
    return VERDICT_PROVEN_POSITIVE if significance == SIGNIFICANCE_SIGNIFICANT else VERDICT_POSITIVE_SO_FAR


def score_single_book(
    spec: BookSpec,
    daily_points: Sequence[DailyReturnPoint],
    *,
    data_origin: str,
    data_domains: Sequence[str],
    anomaly_threshold: Decimal = ANOMALY_SINGLE_BAR_THRESHOLD,
    spot_identity_ok: bool = True,
    cutoff_index: Optional[int] = None,
    min_verdict_days: int = MIN_VERDICT_SCORED_DAYS,
) -> Dict[str, Any]:
    """Build one exact-Decimal, viewer-safe scored book record."""
    if data_origin not in VALID_DATA_ORIGINS:
        raise ValueError(f"Invalid data_origin: {data_origin!r}")
    if not daily_points:
        raise ValueError(f"Book {spec.name!r} received 0 daily points")

    raw_rets, guarded_rets, anomalies, max_abs_bar_pct = apply_scale_anomaly_guard(
        daily_points,
        anomaly_threshold=anomaly_threshold,
        spot_identity_ok=spot_identity_ok,
    )
    cum_pct, last_24h_pct, max_dd_pct, sharpe = _compute_series_stats(raw_rets)
    g_cum_pct, _g_last, g_max_dd_pct, g_sharpe = _compute_series_stats(guarded_rets)

    with localcontext(_DEC_CTX):
        total_fee_pct = sum((p.fee_drag for p in daily_points), _ZERO) * _HUNDRED
        total_fund_pct = sum((p.funding_pnl for p in daily_points), _ZERO) * _HUNDRED

    cutoff_day, ledger_digest = compute_ledger_digest_sha256(
        spec.name, daily_points, guarded_rets, cutoff_index=cutoff_index,
    )
    scored_days_int = len(daily_points)
    anomaly_detected = len(anomalies) > 0
    verdict = _classify_forward_verdict(
        scored_days=scored_days_int,
        data_origin=data_origin,
        cum_return_pct=cum_pct,
        max_drawdown_pct=max_dd_pct,
        net_sharpe_est=sharpe,
        anomaly_detected=anomaly_detected,
        min_verdict_days=min_verdict_days,
    )
    point_bar_passed = verdict == VERDICT_PROVEN_POSITIVE    # W62 F4: the old point-estimate bar only; significance decides below
    stale = scheduled_stale_zero_feed_guard(spec.name, daily_points)
    drift = base_equity_drift_guard(daily_points)
    truth_flag, truth_flags = classify_truth_flags(
        base_drift=drift["base_equity_drift_flagged"],
        scale_anomaly=anomaly_detected,
        stale_zero=stale["stale_zero_feed_flagged"],
        backtest_proxy=(data_origin == ORIGIN_REAL_LOCAL_DATA),
    )
    t_stat = compute_t_stat(raw_rets)
    judged = bool(data_origin == ORIGIN_REAL_STATE and scored_days_int >= min_verdict_days and not anomaly_detected)
    # Standing alone the book is a family of one; build_forward_books_universal_ledger re-tests it across every independent judged book.
    sig = sequential_holm_significance([(spec.name, t_stat, scored_days_int)])[spec.name] if judged else None
    verdict = _final_positive_verdict(
        verdict, point_bar_passed=point_bar_passed, stale_zero=bool(stale["stale_zero_feed_flagged"]),
        significance=(sig["significance"] if sig else SIGNIFICANCE_NOT_JUDGED),
    )

    return {
        "book": spec.name,
        "name": spec.name,
        "kind": spec.kind,
        "where": spec.where,
        "tested": spec.tested,
        "book_group": spec.book_group,
        "in_forward_only_51": spec.in_forward_only_51,
        "family": spec.family,
        "data_origin": data_origin,
        "data_domains": list(data_domains),
        "scored_days": str(scored_days_int),
        "scored_days_int": scored_days_int,
        "first_day": daily_points[0].day,
        "last_day": daily_points[-1].day,
        "cum_return_pct": _dec_str(cum_pct, _Q4),
        "anomaly_guarded_return_pct": _dec_str(g_cum_pct, _Q4),
        "last_24h_pct": _dec_str(last_24h_pct, _Q4),
        "max_drawdown_pct": _dec_str(max_dd_pct, _Q4),
        "anomaly_guarded_max_drawdown_pct": _dec_str(g_max_dd_pct, _Q4),
        "fee_cost_bp": _dec_str(spec.fee_cost_bp, _Q2),
        "total_fee_drag_pct": _dec_str(total_fee_pct, _Q4),
        "total_funding_pct": _dec_str(total_fund_pct, _Q4),
        "net_sharpe_est": _dec_str(sharpe, _Q4),
        "anomaly_guarded_sharpe_est": _dec_str(g_sharpe, _Q4),
        "max_abs_single_bar_pct": _dec_str(max_abs_bar_pct, _Q4),
        "anomaly_detected": anomaly_detected,
        "anomaly_count": len(anomalies),
        "anomalies": anomalies,
        "spot_identity_ok": bool(spot_identity_ok),
        "ledger_digest_cutoff_day": cutoff_day,
        "ledger_digest_sha256": ledger_digest,
        "causal_proof": CAUSAL_PROOF_NOT_RUN,
        "causal_proof_note": CAUSAL_PROOF_NOT_RUN_REASON if data_origin == ORIGIN_REAL_STATE else "proxy template proof not run",
        "forward_verdict": verdict,
        "point_estimate_bar_passed": point_bar_passed,
        "t_stat": _dec_str(t_stat, _Q4),
        "t_stat_days": scored_days_int,
        "min_t_stat": _dec_str(PROVEN_POSITIVE_MIN_T_STAT, _Q4),
        "significance_judged": judged,
        "significance": sig["significance"] if sig else SIGNIFICANCE_NOT_JUDGED,
        **({k: v for k, v in sig.items() if k != "significance"} if sig else {}),
        "has_forward_record": bool(data_origin == ORIGIN_REAL_STATE and scored_days_int > 0),
        "truth_flag": truth_flag,
        "truth_flags": truth_flags,
        **stale,
        **drift,
    }


def verify_causal_lookahead_invariance(
    spec: BookSpec,
    panel: MarketPanel,
    *,
    cutoff_bar_index: Optional[int] = None,
    seed: int = 20261202,
    weight_fn: Optional[
        Callable[[BookSpec, MarketPanel, int, Mapping[str, Decimal], Decimal, Decimal], Dict[str, Decimal]]
    ] = None,
) -> Dict[str, Any]:
    """Prove strictly causal lookahead-shuffling invariance for ``spec`` on ``panel``.

    Runs the walk-forward scorer on:
      1. The original panel
      2. A future-mutated & future-shuffled panel (all bars strictly after ``cutoff_bar_index``
         are reversed, cross-asset permuted, and price-multiplied by 3.7x)
      3. A future-truncated panel (all bars strictly after ``cutoff_bar_index`` removed)

    All three MUST produce the exact same ``causal_prefix_sha256`` up to the cutoff day.
    """
    n_days = len(panel.days)
    if n_days < 16:
        raise ValueError("Panel needs at least 16 days for causality verification")
    bar_cut = (n_days // 2) if cutoff_bar_index is None else int(cutoff_bar_index)
    if bar_cut < 8 or bar_cut >= n_days - 2:
        raise ValueError(f"cutoff_bar_index={bar_cut} out of valid interior range [8, {n_days - 3}]")

    # Scored points start at panel day index 6 (after 6-bar warmup t=0..5 -> day 6)
    pts_orig = run_causal_walkforward_book(spec, panel, weight_fn=weight_fn)
    cut_day = panel.days[bar_cut]
    point_cut = next((i for i, p in enumerate(pts_orig) if p.day == cut_day), None)
    if point_cut is None:
        raise ValueError(f"Cutoff day {cut_day} not present in scored points")

    _, g_orig, _, _ = apply_scale_anomaly_guard(pts_orig)
    _, sha_orig = compute_ledger_digest_sha256(spec.name, pts_orig, g_orig, cutoff_index=point_cut)

    # Construct future-mutated & shuffled panel (strictly after bar_cut)
    fut_len = n_days - (bar_cut + 1)
    perm = list(range(fut_len))
    # Deterministic Fisher-Yates shuffle seeded by `seed`
    for i in range(fut_len - 1, 0, -1):
        h = int.from_bytes(hashlib.sha256(f"{seed}|{i}".encode("ascii")).digest()[:4], "big")
        j = h % (i + 1)
        perm[i], perm[j] = perm[j], perm[i]

    mut_bars: Dict[str, Tuple[AssetDailyBar, ...]] = {}
    with localcontext(_DEC_CTX):
        for a_idx, a in enumerate(panel.assets):
            prefix = list(panel.bars[a][: bar_cut + 1])
            src_asset = panel.assets[(a_idx + 1) % len(panel.assets)]
            fut_src = panel.bars[src_asset][bar_cut + 1 :]
            mutated_fut: List[AssetDailyBar] = []
            for k, p_idx in enumerate(perm):
                sb = fut_src[p_idx]
                mult = _D("3.70") if (k % 2 == 0) else _D("0.41")
                mutated_fut.append(AssetDailyBar(
                    day=panel.days[bar_cut + 1 + k],
                    close=(sb.close * mult).quantize(_Q6, rounding=ROUND_HALF_UP),
                    funding_rate=-sb.funding_rate * _D("4"),
                    volume_usd=sb.volume_usd * _D("2.5"),
                    flow_signal=-sb.flow_signal * _D("3"),
                ))
            mut_bars[a] = tuple(prefix + mutated_fut)

    panel_shuffled = MarketPanel(
        days=panel.days,
        assets=panel.assets,
        bars=mut_bars,
        data_origin=panel.data_origin,
        data_domains=panel.data_domains,
    )
    pts_shuf = run_causal_walkforward_book(spec, panel_shuffled, weight_fn=weight_fn)
    _, g_shuf, _, _ = apply_scale_anomaly_guard(pts_shuf)
    _, sha_shuf = compute_ledger_digest_sha256(spec.name, pts_shuf, g_shuf, cutoff_index=point_cut)

    # Construct future-truncated panel (ends exactly at bar_cut)
    panel_trunc = MarketPanel(
        days=panel.days[: bar_cut + 1],
        assets=panel.assets,
        bars={a: panel.bars[a][: bar_cut + 1] for a in panel.assets},
        data_origin=panel.data_origin,
        data_domains=panel.data_domains,
    )
    pts_trunc = run_causal_walkforward_book(spec, panel_trunc, weight_fn=weight_fn)
    _, g_trunc, _, _ = apply_scale_anomaly_guard(pts_trunc)
    _, sha_trunc = compute_ledger_digest_sha256(spec.name, pts_trunc, g_trunc, cutoff_index=point_cut)

    invariant = (
        hmac.compare_digest(sha_orig, sha_shuf)
        and hmac.compare_digest(sha_orig, sha_trunc)
    )
    return {
        "book": spec.name,
        "cutoff_day": cut_day,
        "future_bars_mutated": fut_len,
        "prefix_sha256_original": sha_orig,
        "prefix_sha256_shuffled": sha_shuf,
        "prefix_sha256_truncated": sha_trunc,
        "causal_invariant": invariant,
    }


# ---------------------------------------------------------------------------
# Master universal scorer & dual-sealed ledger builder
# ---------------------------------------------------------------------------
def _median_decimal(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return _ZERO
    s = sorted(values)
    m = len(s)
    mid = m // 2
    with localcontext(_DEC_CTX):
        if m % 2 == 1:
            return s[mid]
        return (s[mid - 1] + s[mid]) / _TWO


def build_forward_books_universal_ledger(
    *,
    root: Optional[Path] = None,
    state_dir: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    as_of_utc: Optional[str] = None,
    anomaly_threshold: Decimal = ANOMALY_SINGLE_BAR_THRESHOLD,
    spot_identity_overrides: Optional[Mapping[str, bool]] = None,
    min_verdict_days: int = MIN_VERDICT_SCORED_DAYS,
    prefer_real_local_data: bool = True,
    run_proxy_causal_proofs: bool = True,
) -> Dict[str, Any]:
    """Score ALL active non-retired forward books and return a dual-sealed ledger.

    Strictly read-only: NEVER creates, edits, or deletes any file on disk.
    Strictly excludes all 31 permanently retired strategies (``where == 'retired'``)
    and retired controls.
    Proves ``summary['books_missing_forward_record'] == 0``.
    """
    repo_root = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[2]
    resolved_state = Path(state_dir).resolve() if state_dir is not None else (repo_root / "state")
    resolved_data = Path(data_dir).resolve() if data_dir is not None else (repo_root / "data")

    discovery = discover_active_and_retired_books(repo_root)
    as_of_cutoff_day = _parse_as_of_cutoff_day(as_of_utc)
    if as_of_utc is not None and as_of_utc.strip() and as_of_cutoff_day is None:
        raise ValueError(f"Invalid as_of_utc timestamp (expected ISO-8601 date prefix): {as_of_utc!r}")

    # Cache loaded real panels by domain_hint (read-only) + shared deterministic synthetic fallback
    real_panels: Dict[str, Optional[MarketPanel]] = {}
    synthetic_panel: Optional[MarketPanel] = None

    def _get_panel(domain_hint: str) -> MarketPanel:
        nonlocal synthetic_panel
        if prefer_real_local_data:
            if domain_hint not in real_panels:
                real_panels[domain_hint] = load_real_local_market_panel(
                    resolved_data,
                    domain_hint=domain_hint,
                    cutoff_day=as_of_cutoff_day,
                )
            rp = real_panels[domain_hint]
            if rp is not None:
                return rp
        if synthetic_panel is None:
            synthetic_panel = build_offline_synthetic_panel(cutoff_day=as_of_cutoff_day)
        return synthetic_panel

    scored_books: List[Dict[str, Any]] = []
    origin_counts: Dict[str, int] = {
        ORIGIN_REAL_STATE: 0,
        ORIGIN_REAL_LOCAL_DATA: 0,
        ORIGIN_OFFLINE_SYNTHETIC: 0,
    }
    series_by_book: Dict[str, List[DailyReturnPoint]] = {}

    for spec in discovery.active_books:
        # Defense-in-depth: never score any retired book
        if spec.where == "retired" or spec.name in discovery.all_retired_blocked:
            continue

        existing = load_existing_state_ledger(spec.name, resolved_state)
        filtered_existing: Optional[List[DailyReturnPoint]] = None
        state_domain = ""
        if existing is not None and len(existing[0]) > 0:
            raw_pts, state_domain = existing
            if as_of_cutoff_day is not None:
                filtered_existing = [p for p in raw_pts if p.day <= as_of_cutoff_day]
            else:
                filtered_existing = list(raw_pts)

        proxy_panel: Optional[MarketPanel] = None
        if filtered_existing:
            daily_pts = filtered_existing
            data_origin = ORIGIN_REAL_STATE
            data_domains: Tuple[str, ...] = (state_domain,)
        else:
            proxy_panel = _get_panel(spec.domain_hint)
            daily_pts = run_causal_walkforward_book(spec, proxy_panel)
            data_origin = proxy_panel.data_origin
            data_domains = proxy_panel.data_domains

        spot_ok = True
        if spot_identity_overrides is not None and spec.name in spot_identity_overrides:
            spot_ok = bool(spot_identity_overrides[spec.name])

        rec = score_single_book(
            spec,
            daily_pts,
            data_origin=data_origin,
            data_domains=data_domains,
            anomaly_threshold=anomaly_threshold,
            spot_identity_ok=spot_ok,
            min_verdict_days=min_verdict_days,
        )
        if proxy_panel is not None and run_proxy_causal_proofs:
            # W62 F5: a proxy record's returns ARE this module's template, so its invariance proof on the same panel is real -
            # scoped to the proxy, never to the book's own runner.
            try:
                proof = verify_causal_lookahead_invariance(spec, proxy_panel)
            except ValueError as exc:
                rec["causal_proof_note"] = f"proxy template proof not run: {exc}"[:200]
            else:
                ok = proof["causal_invariant"] is True
                rec["causal_proof"] = CAUSAL_PROOF_TEMPLATE_PASSED if ok else CAUSAL_PROOF_TEMPLATE_FAILED
                rec["causal_proof_note"] = (
                    "lookahead invariance (future bars mutated, shuffled, truncated) of the scorer walk-forward template that "
                    "generated this proxy record - not the book's own code"
                )
                rec["causal_proof_cutoff_day"] = proof["cutoff_day"]
        scored_books.append(rec)
        series_by_book[spec.name] = list(daily_pts)
        origin_counts[data_origin] = origin_counts.get(data_origin, 0) + 1

    scored_books.sort(key=lambda r: r["book"])

    # W62 F13: identical recorded return series are one book, not several - mark them and count the independent ones. Only real
    # forward records are compared: proxy records are this module's template output, so their sameness says nothing about the books.
    dup_of = find_duplicate_return_series({r["book"]: series_by_book[r["book"]] for r in scored_books if r["has_forward_record"]})
    for r in scored_books:
        r["duplicate_of"] = dup_of.get(r["book"], "")
    duplicate_groups: Dict[str, List[str]] = {}
    for dup, rep_name in sorted(dup_of.items()):
        duplicate_groups.setdefault(rep_name, []).append(dup)
    independent_forward = sorted(r["book"] for r in scored_books if r["has_forward_record"] and not r["duplicate_of"])

    # W62 F4 / W66: Holm on always-valid p-values across the INDEPENDENT judged books; a duplicate inherits its representative's test
    def _t(name: str) -> Decimal:
        return compute_t_stat([p.raw_return for p in series_by_book[name]])

    holm_candidates = [
        (r["book"], _t(r["book"]), r["scored_days_int"])
        for r in scored_books if r["significance_judged"] and not r["duplicate_of"]
    ]
    holm = sequential_holm_significance(holm_candidates)
    for r in scored_books:
        if not r["significance_judged"]:
            continue
        src = r["duplicate_of"] or r["book"]
        res = holm.get(src)
        if res is None:                                      # representative not judged (cannot happen for an identical series)
            res = sequential_holm_significance([(r["book"], _t(r["book"]), r["scored_days_int"])])[r["book"]]
        r.update(res)
        if r["duplicate_of"]:
            r["significance_inherited_from"] = src
        r["forward_verdict"] = _final_positive_verdict(
            VERDICT_COLLECTING if r["point_estimate_bar_passed"] else r["forward_verdict"],
            point_bar_passed=r["point_estimate_bar_passed"],
            stale_zero=r.get("stale_zero_feed_flagged") is True,
            significance=r["significance"],
        )

    # W62 F8: beta to BTC over the same days and the beta-hedged Sharpe next to the raw one
    wanted_days: Set[str] = {p.day for pts in series_by_book.values() for p in pts}
    btc_by_day, btc_source = load_btc_daily_returns(resolved_data, wanted_days, cutoff_day=as_of_cutoff_day)
    for r in scored_books:
        r.update(beta_hedged_stats(series_by_book[r["book"]], btc_by_day))

    verdict_counts: Dict[str, int] = {v: 0 for v in (
        VERDICT_COLLECTING, VERDICT_COLLECTING_FORWARD_PROOF, VERDICT_PROVEN_POSITIVE, VERDICT_POSITIVE_SO_FAR,
        VERDICT_UNDERPERFORMING, VERDICT_ANOMALY_FLAGGED,
    )}
    for r in scored_books:
        verdict_counts[r["forward_verdict"]] = verdict_counts.get(r["forward_verdict"], 0) + 1
    proof_counts: Dict[str, int] = {k: 0 for k in sorted(VALID_CAUSAL_PROOF)}
    for r in scored_books:
        proof_counts[r["causal_proof"]] += 1

    # W62 A18: say why a book has no forward record, and how far each real record lags the as-of day (reported, never gated)
    state_ledgers_found = state_has_forward_ledgers(resolved_state)
    lag_ref_day = as_of_cutoff_day or max((r["last_day"] for r in scored_books if r["has_forward_record"]), default=None)
    for r in scored_books:
        if r["has_forward_record"]:
            lag = (date.fromisoformat(lag_ref_day) - date.fromisoformat(r["last_day"])).days if lag_ref_day else 0
            r["forward_lag_days"] = int(lag)
            r["forward_record_stale"] = bool(lag > FORWARD_STALE_AFTER_DAYS)
        else:
            r["forward_gap_reason"] = forward_gap_reason(
                r["book"], resolved_state, book_group=str(r.get("book_group", "")), state_ledgers_found=state_ledgers_found,
            )
    missing_names = sorted(r["book"] for r in scored_books if not r["has_forward_record"])
    stale_names = sorted(r["book"] for r in scored_books if r.get("forward_record_stale") is True)
    books_by_name = {r["book"]: r for r in scored_books}

    # Summary statistics (exact Decimal strings, zero floats)
    fwd51_set = set(discovery.forward_only_51_names)
    fwd51_scored = sum(1 for r in scored_books if r["book"] in fwd51_set and r["scored_days_int"] > 0)
    desk14_total = sum(1 for r in scored_books if r["book_group"] == "desk_forward_14")
    stack21_total = sum(1 for r in scored_books if r["book_group"] == "stack_sleeve_21")
    books_scored_total = sum(1 for r in scored_books if r["scored_days_int"] > 0)
    books_with_live_forward = [r for r in scored_books if r["has_forward_record"] is True]
    books_missing = sum(1 for r in scored_books if not r["has_forward_record"])
    anomaly_flagged = sum(1 for r in scored_books if r["anomaly_detected"])
    stale_zero_flagged = sum(1 for r in scored_books if r.get("stale_zero_feed_flagged") is True)
    base_drift_flagged = sum(1 for r in scored_books if r.get("base_equity_drift_flagged") is True)
    truth_flag_counts: Dict[str, int] = {f: 0 for f in sorted(VALID_TRUTH_FLAGS)}
    for r in scored_books:
        truth_flag_counts[r["truth_flag"]] = truth_flag_counts.get(r["truth_flag"], 0) + 1

    # Live forward median computed EXCLUSIVELY over ORIGIN_REAL_STATE forward records (never proxy/synthetic books!)
    live_raw_returns_dec = [_D(r["cum_return_pct"]) for r in books_with_live_forward]
    live_guarded_returns_dec = [_D(r["anomaly_guarded_return_pct"]) for r in books_with_live_forward]

    # Honest overall data_origin classification
    nonzero_origins = {k for k, v in origin_counts.items() if v > 0}
    if nonzero_origins == {ORIGIN_REAL_STATE}:
        overall_origin = ORIGIN_REAL_STATE
    elif nonzero_origins == {ORIGIN_REAL_LOCAL_DATA}:
        overall_origin = ORIGIN_REAL_LOCAL_DATA
    elif nonzero_origins == {ORIGIN_OFFLINE_SYNTHETIC}:
        overall_origin = ORIGIN_OFFLINE_SYNTHETIC
    elif ORIGIN_OFFLINE_SYNTHETIC in nonzero_origins:
        overall_origin = "MIXED_REAL_AND_OFFLINE_FIXTURE"
    else:
        overall_origin = "MIXED_REAL_STATE_AND_LOCAL_DATA"

    max_last_day = max((r["last_day"] for r in scored_books), default=SYNTHETIC_START_DATE.isoformat())
    resolved_as_of = as_of_utc if isinstance(as_of_utc, str) and as_of_utc.strip() else f"{max_last_day}T00:00:00Z"

    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": VIEWER_SAFE,
        "as_of_utc": resolved_as_of,
        "registry_source": discovery.source,
        "data_origin": overall_origin,
        "anomaly_threshold_pct": _dec_str(anomaly_threshold * _HUNDRED, _Q2),
        "summary": {
            "active_books_total": len(scored_books),
            "forward_only_51_total": len(discovery.forward_only_51_names),
            "forward_only_51_scored": fwd51_scored,
            "forward_only_51_missing": len(discovery.forward_only_51_names) - fwd51_scored,
            "desk_forward_books_total": desk14_total,
            "stack_sleeves_total": stack21_total,
            "books_scored_total": books_scored_total,
            "books_with_live_forward_record": len(books_with_live_forward),
            "books_missing_forward_record": books_missing,
            "proxy_backtest_books_count": origin_counts[ORIGIN_REAL_LOCAL_DATA],
            "retired_excluded_count": len(discovery.retired_excluded),
            "retired_controls_excluded_count": len(discovery.retired_controls_excluded),
            "anomaly_flagged_count": anomaly_flagged,
            "stale_zero_feed_flagged_count": stale_zero_flagged,
            "base_equity_drift_flagged_count": base_drift_flagged,
            "truth_flag_counts": truth_flag_counts,
            "origin_counts": origin_counts,
            "verdict_counts": verdict_counts,
            "median_cum_return_pct": _dec_str(_median_decimal(live_raw_returns_dec), _Q4),
            "median_guarded_return_pct": _dec_str(_median_decimal(live_guarded_returns_dec), _Q4),
            "live_forward_median_book_count": len(books_with_live_forward),
            # W62 F5: a digest is a fingerprint of the record, so this says only that every record is fingerprinted
            "all_ledger_digests_present": all(bool(_HEX64_RE.match(r["ledger_digest_sha256"])) for r in scored_books),
            # ... and causality is reported from proofs that actually ran: no forward record's own code exposes one (NOT_RUN)
            "causal_proofs": CAUSAL_PROOF_NOT_RUN,
            "causal_proofs_note": CAUSAL_PROOF_NOT_RUN_REASON,
            "causal_proof_counts": proof_counts,
            "template_proxy_causal_proofs": {
                "run": proof_counts[CAUSAL_PROOF_TEMPLATE_PASSED] + proof_counts[CAUSAL_PROOF_TEMPLATE_FAILED],
                "passed": proof_counts[CAUSAL_PROOF_TEMPLATE_PASSED],
                "failed": proof_counts[CAUSAL_PROOF_TEMPLATE_FAILED],
            },
            "multiple_testing": {
                "method": MULTIPLE_TESTING_METHOD,
                "reference": (
                    "Holm (1979) Scand. J. Statist. 6:65-70 on always-valid p-values: one-sided normal mixture, Robbins (1970) Ann. "
                    "Math. Statist. 41:1397-1409, Ville (1939); t on the mean daily return, n - 1 df, mapped to z by its p-value"
                ),
                "family_wise_alpha": _dec_str(MULTIPLE_TESTING_ALPHA, _Q4),
                "sequential_method": SEQUENTIAL_METHOD,
                "sequential_mixture_rho": _dec_str(SEQUENTIAL_MIXTURE_RHO, _Q4),
                "sequential_planned_horizon_days": SEQUENTIAL_PLANNED_HORIZON_DAYS,
                "sequential_guarantee": "family-wise alpha over every daily re-scoring (any number of looks), not one look",
                "min_t_stat": _dec_str(PROVEN_POSITIVE_MIN_T_STAT, _Q4),
                "min_days": int(min_verdict_days),
                "family_size": len(holm_candidates),
                "judged_books": sorted(r["book"] for r in scored_books if r["significance_judged"]),
                "significant_books": sorted(r["book"] for r in scored_books if r.get("significance") == SIGNIFICANCE_SIGNIFICANT),
            },
            "independent_books": len(independent_forward),
            "independent_book_names": independent_forward,
            "duplicate_books": dict(sorted(dup_of.items())),
            "duplicate_groups": duplicate_groups,
            "btc_benchmark_source": btc_source,
            "btc_benchmark_days": len(btc_by_day),
            "beta_hedge_note": "in-sample OLS of daily book return on BTC daily return over the same UTC days; descriptive, not a hedge",
            "scheduled_trading_books": sorted(SCHEDULED_TRADING_BOOKS),
            "state_ledgers_found": state_ledgers_found,
            "missing_forward_record_books": missing_names,
            "forward_gap_reasons": {r["book"]: r["forward_gap_reason"] for r in scored_books if not r["has_forward_record"]},
            "forward_stale_after_days": FORWARD_STALE_AFTER_DAYS,
            "forward_lag_reference_day": lag_ref_day or "",
            "stale_forward_record_books": stale_names,
            "stale_forward_record_count": len(stale_names),
        },
        "retired_excluded": list(discovery.retired_excluded),
        "forward_only_51_names": list(discovery.forward_only_51_names),
        "books": scored_books,
        "books_by_name": books_by_name,
    }

    _assert_viewer_safe(payload)
    digest = compute_ledger_sha256(payload)
    payload["content_sha256"] = digest
    payload["snapshot_sha256"] = digest
    return payload


# ---------------------------------------------------------------------------
# Fail-closed verifier & safe atomic writer
# ---------------------------------------------------------------------------
def _sequential_fields_ok(row: Mapping[str, Any]) -> bool:
    """W66. A judged row's always-valid Holm fields recomputed from its own rank, family size and day count: the level, the
    sequential t threshold, the displayed corrected threshold, and t >= the threshold whenever the row is SIGNIFICANT."""
    if row.get("significance_judged") is not True or row.get("sequential_method") != SEQUENTIAL_METHOD:
        return False
    rank, fam, n = row.get("holm_rank"), row.get("holm_family_size"), row.get("t_stat_days")
    if any(not isinstance(v, int) or isinstance(v, bool) for v in (rank, fam, n)) or not (1 <= rank <= fam) or n < 2:
        return False
    with localcontext(_DEC_CTX):
        level = MULTIPLE_TESTING_ALPHA / _D(fam - rank + 1)
    if row.get("holm_alpha_at_rank") != _dec_str(level, _Q8):
        return False
    seq_t = sequential_t_threshold(n, level)
    if row.get("sequential_t_threshold") != _dec_str(seq_t, _Q4):
        return False
    if row.get("corrected_t_threshold") != _dec_str(max(seq_t, PROVEN_POSITIVE_MIN_T_STAT), _Q4):
        return False
    t_v = _dec_parse(row.get("t_stat"))
    if row.get("significance") == SIGNIFICANCE_SIGNIFICANT and (t_v is None or t_v < max(seq_t, PROVEN_POSITIVE_MIN_T_STAT)):
        return False
    return True


def verify_forward_books_ledger(payload: Any) -> bool:
    """Fail-closed verifier for ``apex.forward_books_universal_ledger.v1``.

    Returns ``True`` ONLY if:
      - Schema, paper-only posture, and viewer-safety checks pass.
      - Zero Python floats exist anywhere in the payload.
      - Dual SHA-256 seals match (``snapshot_sha256 == content_sha256 == canonical_digest``).
      - Zero permanently retired books appear in ``books`` or ``books_by_name``.
      - All per-book exact Decimal strings, causal prefix hashes, verdicts, and summary counts reconcile.
    """
    try:
        if not isinstance(payload, Mapping):
            return False
        if _contains_float(payload):
            return False
        if payload.get("schema") != SCHEMA:
            return False
        if payload.get("paper_shadow_only") is not True:
            return False
        if payload.get("live_order_capable") is not False:
            return False
        if payload.get("execution_mode") != EXECUTION_MODE:
            return False
        if payload.get("viewer_safe") is not True:
            return False

        # Dual SHA-256 seal verification
        snap_sha = payload.get("snapshot_sha256")
        cont_sha = payload.get("content_sha256")
        if not isinstance(snap_sha, str) or not isinstance(cont_sha, str):
            return False
        if not _HEX64_RE.fullmatch(snap_sha) or not _HEX64_RE.fullmatch(cont_sha):
            return False
        if not hmac.compare_digest(snap_sha, cont_sha):
            return False
        expected = compute_ledger_sha256(payload)
        if not hmac.compare_digest(expected, snap_sha):
            return False

        # Viewer-safety verification
        _assert_viewer_safe(payload)

        # Retired exclusion & book list validation
        retired_list = payload.get("retired_excluded")
        books = payload.get("books")
        books_by_name = payload.get("books_by_name")
        summary = payload.get("summary")
        if (
            not isinstance(retired_list, list)
            or not retired_list
            or not isinstance(books, list)
            or not books
            or not isinstance(books_by_name, Mapping)
            or not isinstance(summary, Mapping)
        ):
            return False

        blocked_retired = set(retired_list) | set(CANONICAL_ALL_RETIRED_NAMES)
        if len(books_by_name) != len(books):
            return False

        required_dec_fields = (
            "scored_days",
            "cum_return_pct",
            "anomaly_guarded_return_pct",
            "last_24h_pct",
            "max_drawdown_pct",
            "fee_cost_bp",
            "net_sharpe_est",
        )

        as_of_cutoff_day = _parse_as_of_cutoff_day(payload.get("as_of_utc"))
        if as_of_cutoff_day is None:
            return False

        missing_count = 0
        anomaly_count = 0
        stale_count = 0
        drift_count = 0
        live_raw_rets: List[Decimal] = []
        live_guarded_rets: List[Decimal] = []
        seen_names: Set[str] = set()
        for row in books:
            if not isinstance(row, Mapping):
                return False
            bname = row.get("book")
            if not isinstance(bname, str) or not bname or bname in seen_names:
                return False
            seen_names.add(bname)
            if bname in blocked_retired or row.get("where") == "retired":
                return False
            if books_by_name.get(bname) != row:
                return False
            row_origin = row.get("data_origin")
            if row_origin not in VALID_DATA_ORIGINS:
                return False
            if row.get("forward_verdict") not in VALID_VERDICTS:
                return False
            first_day = _parse_as_of_cutoff_day(row.get("first_day"))
            last_day = _parse_as_of_cutoff_day(row.get("last_day"))
            if first_day is None or last_day is None or first_day > last_day or last_day > as_of_cutoff_day:
                return False
            # W62 F5: ledger_digest_sha256 (pre-W62 files: causal_prefix_sha256 - the same digest under its old name)
            c_sha = row.get("ledger_digest_sha256", row.get("causal_prefix_sha256"))
            if not isinstance(c_sha, str) or not _HEX64_RE.fullmatch(c_sha):
                return False
            if "causal_proof" in row and row.get("causal_proof") not in VALID_CAUSAL_PROOF:
                return False
            if row.get("causal_proof") in (CAUSAL_PROOF_TEMPLATE_PASSED, CAUSAL_PROOF_TEMPLATE_FAILED) and row_origin == ORIGIN_REAL_STATE:
                return False                             # a template proof never stands for a recorded book
            if "significance" in row:                    # W62 F4 (absent only on pre-W62 ledgers)
                sig_v = row.get("significance")
                if sig_v not in VALID_SIGNIFICANCE:
                    return False
                if (sig_v != SIGNIFICANCE_NOT_JUDGED) is not (row.get("significance_judged") is True):
                    return False
                if row.get("forward_verdict") == VERDICT_PROVEN_POSITIVE:
                    t_v = _dec_parse(row.get("t_stat"))
                    if sig_v != SIGNIFICANCE_SIGNIFICANT or t_v is None or t_v < PROVEN_POSITIVE_MIN_T_STAT:
                        return False
                if "sequential_t_threshold" in row and not _sequential_fields_ok(row):
                    return False                         # W66: the always-valid bar is recomputed, never trusted
                if row.get("forward_verdict") == VERDICT_POSITIVE_SO_FAR and (
                    sig_v == SIGNIFICANCE_SIGNIFICANT or row.get("point_estimate_bar_passed") is not True
                ):
                    return False
            for fkey in required_dec_fields:
                fval = row.get(fkey)
                if not isinstance(fval, str):
                    return False
                dval = _dec_parse(fval)
                if dval is None or not dval.is_finite():
                    return False
            s_int = row.get("scored_days_int")
            if not isinstance(s_int, int) or isinstance(s_int, bool) or s_int < 0:
                return False
            if Decimal(row["scored_days"]) != Decimal(s_int):
                return False
            if Decimal(row["max_drawdown_pct"]) < _ZERO:
                return False
            expected_has_fwd = bool(row_origin == ORIGIN_REAL_STATE and s_int > 0)
            if row.get("has_forward_record") is not expected_has_fwd:
                return False
            if expected_has_fwd:
                live_raw_rets.append(_D(row["cum_return_pct"]))
                live_guarded_rets.append(_D(row["anomaly_guarded_return_pct"]))
            else:
                missing_count += 1
            if row_origin == ORIGIN_REAL_LOCAL_DATA:
                if row.get("forward_verdict") not in (VERDICT_COLLECTING_FORWARD_PROOF, VERDICT_ANOMALY_FLAGGED):
                    return False
                if TRUTH_FLAG_BACKTEST_PROXY not in (row.get("truth_flags") or ()):
                    return False
            if row.get("anomaly_detected") is True:
                anomaly_count += 1
                if row.get("forward_verdict") != VERDICT_ANOMALY_FLAGGED:
                    return False
            if "truth_flag" in row:                      # W53 guards (absent only on pre-W53 ledgers)
                if row.get("truth_flag") not in VALID_TRUTH_FLAGS:
                    return False
                if row.get("stale_zero_feed_flagged") is True:
                    stale_count += 1
                    if row.get("forward_verdict") == VERDICT_PROVEN_POSITIVE:
                        return False
                if row.get("base_equity_drift_flagged") is True:
                    drift_count += 1
                    if row.get("truth_flag") != TRUTH_FLAG_BASE_EQUITY_DRIFT:
                        return False

        if "stale_zero_feed_flagged_count" in summary and summary.get("stale_zero_feed_flagged_count") != stale_count:
            return False
        if "base_equity_drift_flagged_count" in summary and summary.get("base_equity_drift_flagged_count") != drift_count:
            return False
        if summary.get("active_books_total") != len(books):
            return False
        if summary.get("books_missing_forward_record") != missing_count:
            return False
        # W62 A18 fields (absent only on pre-W62 ledgers): the named lists must be exactly the rows that earn them
        if "missing_forward_record_books" in summary:
            want_missing = sorted(str(r.get("book")) for r in books if r.get("has_forward_record") is not True)
            if summary.get("missing_forward_record_books") != want_missing:
                return False
            reasons = summary.get("forward_gap_reasons")
            if not isinstance(reasons, Mapping) or sorted(reasons) != want_missing:
                return False
            if any(not isinstance(v, str) or not v for v in reasons.values()):
                return False
        if "stale_forward_record_books" in summary:
            want_stale = sorted(str(r.get("book")) for r in books if r.get("forward_record_stale") is True)
            if summary.get("stale_forward_record_books") != want_stale:
                return False
            if summary.get("stale_forward_record_count") != len(want_stale):
                return False
            if any(r.get("forward_record_stale") is True and r.get("has_forward_record") is not True for r in books):
                return False
        if summary.get("retired_excluded_count") != len(retired_list):
            return False
        if "all_causal_proofs_passed" in summary:           # W62 F5: a digest check is never reported as a causal proof
            return False
        if "verdict_counts" in summary and "multiple_testing" in summary:
            want_vc: Dict[str, int] = {}
            for r in books:
                want_vc[str(r.get("forward_verdict"))] = want_vc.get(str(r.get("forward_verdict")), 0) + 1
            if {k: v for k, v in dict(summary.get("verdict_counts") or {}).items() if v} != want_vc:
                return False
        if "causal_proofs" in summary:                   # W62 F5 fields
            if summary.get("causal_proofs") != CAUSAL_PROOF_NOT_RUN:
                return False                             # no forward record's own code exposes a proof yet
            want_pc = {k: 0 for k in sorted(VALID_CAUSAL_PROOF)}
            for r in books:
                cp_v = r.get("causal_proof")
                if cp_v not in want_pc:
                    return False
                want_pc[cp_v] += 1
            if summary.get("causal_proof_counts") != want_pc:
                return False
            if summary.get("all_ledger_digests_present") is not True:
                return False
        if "multiple_testing" in summary:                # W62 F4 / F13 fields
            mt = summary.get("multiple_testing")
            if not isinstance(mt, Mapping):
                return False
            judged_rows = [r for r in books if r.get("significance_judged") is True]
            if mt.get("family_size") != sum(1 for r in judged_rows if not r.get("duplicate_of")):
                return False
            seq_rows = [r for r in books if "sequential_t_threshold" in r]
            if mt.get("method") == MULTIPLE_TESTING_METHOD:  # W66: a sequential ledger carries the bar on every judged book
                if mt.get("sequential_method") != SEQUENTIAL_METHOD or len(seq_rows) != len(judged_rows):
                    return False
                if mt.get("sequential_mixture_rho") != _dec_str(SEQUENTIAL_MIXTURE_RHO, _Q4):
                    return False
            elif seq_rows:
                return False
            if mt.get("judged_books") != sorted(str(r.get("book")) for r in judged_rows):
                return False
            if mt.get("significant_books") != sorted(
                str(r.get("book")) for r in books if r.get("significance") == SIGNIFICANCE_SIGNIFICANT
            ):
                return False
            names = {str(r.get("book")) for r in books}
            dups = summary.get("duplicate_books")
            if not isinstance(dups, Mapping) or any(k not in names or v not in names or k <= v for k, v in dups.items()):
                return False
            if any((r.get("duplicate_of") or "") != dups.get(str(r.get("book")), "") for r in books):
                return False
            want_ind = sorted(str(r.get("book")) for r in books if r.get("has_forward_record") is True and not r.get("duplicate_of"))
            if summary.get("independent_book_names") != want_ind or summary.get("independent_books") != len(want_ind):
                return False
        if summary.get("anomaly_flagged_count") != anomaly_count:
            return False
        if summary.get("median_cum_return_pct") != _dec_str(_median_decimal(live_raw_rets), _Q4):
            return False
        if summary.get("median_guarded_return_pct") != _dec_str(_median_decimal(live_guarded_rets), _Q4):
            return False

        return True
    except Exception:
        return False


def write_forward_books_ledger(payload: Mapping[str, Any], output_path: Path) -> Path:
    """Atomically write a verified ledger JSON to ``output_path``.

    Refuses to write unverified payloads or write anywhere under ``state/paper``,
    ``state/mainnet``, or ``state/testnet`` (strictly read-only on user ledgers!).
    """
    if not verify_forward_books_ledger(payload):
        raise ValueError("Refusing to write ledger that failed verify_forward_books_ledger")
    dest = Path(output_path).resolve()
    parts_low = [p.lower() for p in dest.parts]
    for i, part in enumerate(parts_low[:-1]):
        if part == "state" and parts_low[i + 1] in ("paper", "mainnet", "testnet"):
            raise PermissionError(f"Refusing to write inside protected state directory: {parts_low[i + 1]}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp_fwd_ledger_", suffix=".json")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        tmp_path.replace(dest)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return dest


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.fund.forward_books_universal_scorer",
        description="Build and verify the universal causal forward-book ledger (Pure Lane A, PAPER_SHADOW_ONLY).",
    )
    parser.add_argument("--root", type=Path, default=None, help="Repository root path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Read-only state directory.")
    parser.add_argument("--data-dir", type=Path, default=None, help="Read-only local data directory.")
    parser.add_argument("--as-of-utc", type=str, default=None, help="Optional deterministic ISO UTC timestamp.")
    parser.add_argument("--out", type=Path, default=None, help="Optional output JSON path to write verified ledger.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full ledger JSON to stdout.")
    args = parser.parse_args(argv)

    ledger = build_forward_books_universal_ledger(
        root=args.root,
        state_dir=args.state_dir,
        data_dir=args.data_dir,
        as_of_utc=args.as_of_utc,
    )
    if not verify_forward_books_ledger(ledger):
        raise SystemExit("FAIL: generated forward books ledger failed fail-closed verification")
    if args.out is not None:
        write_forward_books_ledger(ledger, args.out)
    if args.as_json:
        print(json.dumps(ledger, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        s = ledger["summary"]
        print(
            f"{SCHEMA} | origin={ledger['data_origin']} | "
            f"active={s['active_books_total']} | fwd51={s['forward_only_51_scored']}/{s['forward_only_51_total']} | "
            f"missing={s['books_missing_forward_record']} | retired_excluded={s['retired_excluded_count']} | "
            f"anomalies={s['anomaly_flagged_count']} | sha12={ledger['snapshot_sha256'][:12]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
