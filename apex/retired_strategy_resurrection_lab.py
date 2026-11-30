"""Wave 34-A: Real-Data Retired & Archived Strategy Resurrection Lab.

Pure Lane A, offline / paper-shadow only. The Wave 33-B registry
(``apex/universal_strategy_infra_adapter.py``) marks 23 modules ``CLOSED_FAILED_ARCHIVED``.
For each one this lab asks a single question and answers it honestly: does the full Wave 26-34
institutional upgrade stack rescue it on real local data, under realistic costs, without opening
any sealed holdout?

Why it exists
-------------
The archived studies failed under raw tight stops, taker fees, no regime throttle, no online
changepoint sizing and no toxicity veto. Some of them might pass with the newer stack. Others are
dead for structural reasons that no overlay can fix. The lab separates the two with one shared,
pre-specified upgrade stack, one shared cost model and one shared statistical bar. Nothing is
tuned per strategy on results. A strategy that still fails is recorded ``STILL_FAILED_CONFIRMED``,
with its numbers and the reason.

Roles (23 modules, no double counting)
--------------------------------------
* 19 ``CORE_ENGINE`` rows are simulated BEFORE (``legacy_baseline``) and AFTER (``wave34_upgraded``):
  9 HL_EDGE 142-151 engines, 7 Throne rules, ``strategies.hl_mm.policy``, ``gold_sar.engine`` and
  ``strategies.stopgrid``.
* 4 companion rows (``gold_sar.study``, ``strategies.stopgrid_study``, ``strategies.hl_mm.paper``,
  ``strategies.hl_mm.study``) are ``STUDY_HARNESS`` / ``PAPER_ADAPTER`` twins. They trade nothing of
  their own, so they get ``COMPANION_HARNESS_LINKED`` and their core engine's verdict. They are never
  counted in the resurrection totals.

Clocks and causality (math spec)
--------------------------------
* Daily books: bars labelled by UTC day ``t``. Weights are decided at the close of ``t`` from data
  through ``t``, held over ``t+1``, and earn ``r[t+1]`` minus funding ``w[t] * F[t+1]`` (a long pays
  positive funding). Turnover ``|w[t] - w[t-1]|`` pays at ``t``.
* Intraday bars are labelled by bar-open time and usable only at their close. A signal at bar ``t``
  fills at bar ``t+1``: as a taker at the open, or (ALO) at a resting limit that fills only when the
  bar trades *through* the limit by ``TRADE_THROUGH_BP`` (pessimistic queue). Inside a bar the stop
  is checked before the target, and a bar that gaps through a level fills at the open.
* Daily regime inputs reach an intraday bar on day ``D`` only from day ``D-1``'s completed close.
  Hourly BOCPD state reaches a bar only after the hour has closed.
* Holdout discipline (``docs/GROUND_TRUTH.md`` section 5): on real data every engine runs only inside
  its registered development window. The chronological split (60 % in-sample, purge gap, then
  out-of-sample) happens inside that window, so every sealed holdout stays unopened. The upgrade
  stack was designed after those development failures were known. The out-of-sample segment is
  therefore *pseudo* out-of-sample. Only the sealed holdouts are clean, and a pass here earns a
  registration and a paper shadow, never capital.

Upgrade stack (each one a causal overlay, fixed in advance, identical for every engine)
---------------------------------------------------------------------------------------
1. ``atr4x_vol_adaptive_stop``: an initial stop of ``max(4x ATR(14), the rule's own stop)`` at the
   strategy's own bar timeframe, plus a trailing stop at the same ATR multiple. An upgrade only ever
   widens a stop. Daily books use the volatility-adaptive form: a coin whose one-day adverse move
   exceeds 4x its ATR% is flattened for 7 days.
2. ``btc_ma200_macro_stress_regime_throttle``: BTC below its 200-day MA gives 0.50x. A macro stress
   proxy (10d / 180d realised vol > 1.5) gives 0.50x. Both give 0.25x (the adapter's multipliers). The R2
   box-spread history is not on disk, so the vol-spike proxy (HL_EDGE 151's rule) stands in and is
   labelled as a proxy. Stock books use the equal-weight stock index. Gold uses PAXG's own trend.
3. ``online_bocpd_adaptive_conformal_sizing``: an Adams-MacKay online changepoint posterior on
   vol-standardised returns (Normal-Gamma prior, hazard 1/200, run length truncated at 200), times a
   split-conformal scale ``clamp(1.645 / q90(|z|), 0.15, 1)``. Combined:
   ``clamp((1 - 0.85 * P(run < 10)) * conformal, 0.15, 1.00)``.
4. ``hl_cancel_priority_alo_maker_hip3_growth``: post-only entries and targets as HL ALO makers
   (1.5 bp core maker fee, a ``MAKER_AS_HAIRCUT_BP`` adverse-selection haircut on every maker fill,
   and no fill without a trade-through, so missed fills are a real cost). Stops, reversals and
   cascade exits stay takers. HIP-3 growth mode cuts the xyz taker fee 90 % (9.0 -> 0.9 bp), and
   applies only where the venue really runs growth mode: never ``xyz:GOLD``. Daily books are credited with the
   *real-tape-anchored* maker saving measured by the upgraded bounded maker engine (below), floored
   at 0 and capped at the registered 1.5 bp maker bar. HL's cancel-priority within a block cannot be
   resolved from bars, so it earns no credit.
5. ``center_book_internal_crossing``: a standalone engine is credited with crossing 10 % of its
   turnover internally. That sits below the smallest cross-sleeve netting cut measured in the repo
   (13.29 %, HL_EDGE 151). The combined portfolio A/B measures actual netting where engines share
   coins.
6. ``o2_o4_cascade_manipulation_vpin_veto``: VPIN from Binance taker-buy volume (``tbq``), or bulk
   volume classification where ``tbq`` is missing, against its own trailing 90th percentile, plus a
   5-sigma jump cascade flag. Toxic or cascading bars block new risk. Reductions are never blocked.
7. ``strategy_specific_structural_fix``: one named, pre-specified fix per engine, motivated by the
   recorded failure (see ``ARCHIVED_SPECS``).

Cost model (Decimal bp, no mid fills, never zero-cost)
-------------------------------------------------------
Legacy columns use each study's own registered cost model: 4.5 bp taker plus a 2 / 6 bp slippage
tier, Throne's 13 bp round trip, xyz 10 bp per side, a 100 bp delist penalty, funding as paid.
Upgraded columns use the explicit fill simulations above. The bar-level maker simulator is
calibrated by difference-in-differences against the real HL tape:
``anchored = real_tape_mean(legacy algo) + [sim(upgraded) - sim(legacy algo)]``. Real tape outranks
bar simulation.

Statistics
----------
Daily net returns (annualised with sqrt(365), or sqrt(252) for stocks). Sharpe, Sortino, max
drawdown, Calmar, win rate, profit factor, turnover and cost drag, reported for the full window and
for in-sample and out-of-sample. Bailey & Lopez de Prado DSR (``apex.fund.benchmark_certifier``) with
``n_trials_effective = REGISTRY_TRIALS + every new configuration evaluated here + the discarded pilot``, and firm Sharpe
sd 0.91. CSCV PBO (the ``apex.validation.overfit.pbo_cscv`` rank-logit algorithm, re-implemented here without
its diagnostic slope fit, which raises on degenerate in-sample metrics) over ten chronological blocks of the
six-configuration family: legacy, upgraded, and four single-upgrade ablations.

Verdicts
--------
* ``RESURRECTED_PASS``: sharpe_oos >= 0.75, sharpe_full >= 0.65, dsr >= 0.80, pbo <= 0.35,
  max_dd_pct <= 25, trade_count >= 25, causal proof ok, and sharpe_delta_oos > 0.25.
* ``PROMISING_BORDERLINE_SHADOW``: sharpe_oos >= 0.35, sharpe_delta_oos > 0.25, causal proof ok.
* Execution overlays must also clear their own registered real-tape bar (HL_EDGE 145/149). A Sharpe of
  a daily-averaged cost-saving stream is not comparable to a strategy Sharpe. PASS needs a mean saving
  above 1.5 bp, t >= 2, and both sides positive; BORDERLINE needs a positive mean with t >= 2.
* Robustness diagnostics are reported for every engine and are never gates: double cost, one day late
  (books), and the share of the best calendar quarter with OOS Sharpe excluding it.
* ``STILL_FAILED_CONFIRMED``: everything else. It stays archived.
* ``COMPANION_HARNESS_LINKED``: the four harness twins.

Causality proof
---------------
For every core engine the upgraded decision path (weights, exposures, quotes or execution actions)
is computed twice on a truncated panel: once as is, and once with every bar after ``t_cut``
deterministically mutated. The ``[0..t_cut]`` prefix must hash bit-for-bit identical
(``prefix_sha256``). The same engine is then fed a one-bar lookahead leak, as a negative control, and
the harness must detect it.

Invariants: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, zero ``apex.live``
imports, zero network I/O, zero order submission, zero key handling, and zero wall-clock reads
(explicit ``now_ms``). Floats are research statistics only. Fees, costs, risk accounting and every
reported metric are exact ``Decimal`` strings. ``NaN``, ``Inf``, bool-as-number and empty inputs
fail closed. The snapshot (``schema = "apex.retired_resurrection_lab.v1"``) carries no floats, host
paths, URLs or secrets, and is sealed with ``snapshot_sha256``.

CLI:
  python -m apex.retired_strategy_resurrection_lab --data-dir PATH [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import itertools
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np

from apex.cross_exchange_edge_loophole_matrix import (
    HL_HIP3_GROWTH_TAKER_BP,
    HL_HIP3_STANDARD_TAKER_BP,
)
from apex.fund.benchmark_certifier import DEFAULT_FIRM_SR_SD, compute_psr_dsr
from apex.trials import REGISTRY_TRIALS
from apex.universal_strategy_infra_adapter import (
    BOCPD_SHOCK_ATTENUATION,
    CLOSED_STRATEGY_IDS,
    CURATED_CATALOG,
    REGIME_CRISIS_MULT,
    REGIME_NORMAL_MULT,
    REGIME_STRESS_MULT,
    SIZE_MULT_CAP,
    SIZE_MULT_FLOOR,
    STATUS_CLOSED,
)

# ---------------------------------------------------------------------------
# Constitutional constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.retired_resurrection_lab.v1"
WAVE: str = "34-A"
SAMPLE_NOW_MS: int = 1_796_000_000_000  # 2026-11-30T00:53:20Z

DATA_ORIGIN_REAL = "LOCAL_REAL_PARQUET"
DATA_ORIGIN_SYNTH = "CI_DETERMINISTIC_BENCHMARK"
DATA_ORIGIN_MIXED = "MIXED_LOCAL_REAL_AND_CI_BENCHMARK"

COHORT_HL_EDGE = "HL_EDGE_142_151"
COHORT_THRONE = "THRONE_7"
COHORT_HL_MM = "HL_MM_3"
COHORT_GOLD_GRID = "GOLD_SAR_STOPGRID_4"
COHORTS: tuple[str, ...] = (COHORT_HL_EDGE, COHORT_THRONE, COHORT_HL_MM, COHORT_GOLD_GRID)

ROLE_CORE = "CORE_ENGINE"
ROLE_STUDY = "STUDY_HARNESS"
ROLE_PAPER = "PAPER_ADAPTER"

KIND_BOOK = "DAILY_CROSS_SECTIONAL_BOOK"
KIND_EXEC = "EXECUTION_OVERLAY"
KIND_DIR = "INTRADAY_DIRECTIONAL"
KIND_MM = "MARKET_MAKER"
KIND_GRID = "STOP_GRID"
KIND_SAR = "STOP_AND_REVERSE"
KIND_COMPANION = "COMPANION"

VERDICT_PASS = "RESURRECTED_PASS"
VERDICT_BORDERLINE = "PROMISING_BORDERLINE_SHADOW"
VERDICT_FAILED = "STILL_FAILED_CONFIRMED"
VERDICT_COMPANION = "COMPANION_HARNESS_LINKED"
VERDICTS: tuple[str, ...] = (VERDICT_PASS, VERDICT_BORDERLINE, VERDICT_FAILED, VERDICT_COMPANION)

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def _D(text: str) -> Decimal:
    return Decimal(text)


# Verdict bars (exact Decimal; compared against Decimal-quantised metrics).
BAR_PASS_SHARPE_OOS = _D("0.75")
BAR_PASS_SHARPE_FULL = _D("0.65")
BAR_PASS_DSR = _D("0.80")
BAR_PASS_PBO = _D("0.35")
BAR_PASS_MAX_DD_PCT = _D("25.0")
BAR_PASS_MIN_TRADES = 25
BAR_MIN_SHARPE_DELTA_OOS = _D("0.25")
BAR_BORDER_SHARPE_OOS = _D("0.35")

IS_FRACTION = 0.60
PURGE_FRACTION = 0.02
MIN_PURGE_DAYS = 5
PBO_BLOCKS = 10

# Upgrade flags
UPG_STOP = "atr4x_vol_adaptive_stop"
UPG_REGIME = "btc_ma200_macro_stress_regime_throttle"
UPG_BOCPD = "online_bocpd_adaptive_conformal_sizing"
UPG_EXEC = "hl_cancel_priority_alo_maker_hip3_growth"
UPG_CENTER = "center_book_internal_crossing"
UPG_TOXIC = "o2_o4_cascade_manipulation_vpin_veto"
UPG_STRUCT = "strategy_specific_structural_fix"
UPGRADE_FLAGS: tuple[str, ...] = (UPG_STOP, UPG_REGIME, UPG_BOCPD, UPG_EXEC, UPG_CENTER, UPG_TOXIC, UPG_STRUCT)

# Cost model (bp, exact Decimal). Sources: docs/GROUND_TRUTH.md s1, docs/HL_EDGE.md 142-151,
# docs/THRONE_AUDIT.md, docs/research/{mm,gold_sar,stopgrid}/REPORT.md.
HL_CORE_TAKER_BP = _D("4.5")
HL_CORE_MAKER_BP = _D("1.5")
BINANCE_USDM_TAKER_BP = _D("5.0")
SLIP_LARGE_BP = _D("2.0")
SLIP_SMALL_BP = _D("6.0")
THRONE_SIDE_BP = _D("6.5")  # 13 bp round trip = 2 x (4.5 taker + 2 slippage)
XYZ_STANDARD_SIDE_BP = HL_HIP3_STANDARD_TAKER_BP + _D("1.0")  # 10.0 bp (HL_EDGE 147 primary bar)
XYZ_GROWTH_SIDE_BP = HL_HIP3_GROWTH_TAKER_BP + _D("2.1")  # 3.0 bp (HL_EDGE 147 growth-mode reference)
XYZ_FUNDING_ANN = _D("0.0548")
DELIST_PENALTY_BP = _D("100")
MAKER_AS_HAIRCUT_BP = _D("1.0")
HALF_SPREAD_LARGE_BP = _D("0.5")
HALF_SPREAD_SMALL_BP = _D("1.5")
TRADE_THROUGH_BP = _D("1.0")
REAL_TAPE_MAKER24_MEAN_SAVING_BP = _D("-0.189")  # HL_EDGE 145, 258 real-tape windows
REAL_TAPE_BOUNDED_MEAN_SAVING_BP = _D("-0.366")  # HL_EDGE 149, 336 real-tape windows
ALO_BOOK_SAVING_CAP_BP = _D("1.5")  # registered maker bar (HL_EDGE 145/149)
CENTER_BOOK_STANDALONE_CROSS_FRACTION = _D("0.10")
REF_CARRY_TURNOVER_ANN = _D("50")
RISK_PER_TRADE = 0.005  # Throne book: each trade risks 0.5 % of equity at its stop
MAX_TRADE_NOTIONAL = 2.0  # mainnet gross cap 2.0x per coin-strategy book

SECONDS_DAY_MS = 86_400_000
HOUR_MS = 3_600_000

LARGE_TIER_COINS: frozenset[str] = frozenset({"BTC", "ETH", "SOL", "XRP", "BNB", "DOGE"})


class ResurrectionLabError(ValueError):
    """Fail-closed error with a stable machine code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


# ---------------------------------------------------------------------------
# Exact Decimal helpers
# ---------------------------------------------------------------------------


def _dec(value: Any, name: str = "value") -> Decimal:
    """Strict finite Decimal conversion. Bool, None, NaN and Inf fail closed."""
    if isinstance(value, bool) or value is None:
        raise ResurrectionLabError("BAD_NUMBER", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, (int, np.integer)):
        out = Decimal(int(value))
    elif isinstance(value, (float, np.floating)):
        f = float(value)
        if not math.isfinite(f):
            raise ResurrectionLabError("NON_FINITE", f"{name} is not finite")
        out = Decimal(repr(f))
    elif isinstance(value, str):
        try:
            out = Decimal(value)
        except InvalidOperation as exc:
            raise ResurrectionLabError("BAD_NUMBER", f"{name} is not numeric") from exc
    else:
        raise ResurrectionLabError("BAD_NUMBER", f"{name} has unsupported type {type(value).__name__}")
    if not out.is_finite():
        raise ResurrectionLabError("NON_FINITE", f"{name} is not finite")
    return out


def _qs(value: Any, places: int = 4) -> str:
    """Quantised Decimal string (viewer-safe, never a float)."""
    d = _dec(value)
    with localcontext(_CTX):
        out = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    if out == 0:
        out = abs(out)
    return format(out, "f")


def _clamp_f(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


def _array_sha256(arr: np.ndarray) -> str:
    """Bit-for-bit hash of a float64 array (NaN payloads included)."""
    a = np.ascontiguousarray(np.asarray(arr, dtype=np.float64))
    h = hashlib.sha256()
    h.update(str(a.shape).encode("ascii"))
    h.update(a.tobytes())
    return h.hexdigest()


def _iso_day(d: np.datetime64) -> str:
    return str(np.datetime64(d, "D"))


def _iso_ms(ms: int) -> str:
    return str(np.datetime64(int(ms), "ms")).replace("T", " ")[:19] + "Z"


# ---------------------------------------------------------------------------
# Upgrade configuration family (pre-specified; identical for every engine)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UpgradeConfig:
    config_id: str
    structural: bool
    stop: bool
    regime: bool
    bocpd: bool
    toxicity: bool
    execution: bool
    center: bool

    @property
    def is_legacy(self) -> bool:
        return not (self.structural or self.stop or self.regime or self.bocpd or self.toxicity or self.execution or self.center)


CFG_LEGACY = UpgradeConfig("legacy_baseline", False, False, False, False, False, False, False)
CFG_UPGRADED = UpgradeConfig("wave34_upgraded", True, True, True, True, True, True, True)
CONFIG_FAMILY: tuple[UpgradeConfig, ...] = (
    CFG_LEGACY,
    CFG_UPGRADED,
    replace(CFG_UPGRADED, config_id="ablate_regime", regime=False),
    replace(CFG_UPGRADED, config_id="ablate_bocpd_conformal", bocpd=False),
    replace(CFG_UPGRADED, config_id="ablate_toxicity_veto", toxicity=False),
    replace(CFG_UPGRADED, config_id="ablate_execution", execution=False, center=False),
)
CONFIG_IDS: tuple[str, ...] = tuple(c.config_id for c in CONFIG_FAMILY)

# ---------------------------------------------------------------------------
# The 23 archived modules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchivedSpec:
    strategy_id: str
    cohort: str
    role: str
    engine_kind: str
    registry_ref: str
    recorded_failure: str
    legacy_rules: str
    upgraded_rules: str
    structural_fix: str
    linked_core: str = ""
    dev_window: tuple[str, str] | None = None
    locked_holdout: str = ""

    @property
    def module_path(self) -> str:
        return "apex/" + self.strategy_id.replace(".", "/") + ".py"

    @property
    def catalog_key(self) -> str:
        return self.strategy_id.replace(".", "/")


_HL142_151_HOLD = "registered holdout sealed by HoldoutGuard; never read here"

ARCHIVED_SPECS: tuple[ArchivedSpec, ...] = (
    # ---------------- Cohort 1: HL_EDGE 142-151 ----------------
    ArchivedSpec(
        "strategies.funding_persistence", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 142",
        "Dev 2024-02-01..2025-11-30: net Sharpe 0.0805, max DD 18.17 %, NW t 0.099, double-cost Sharpe -0.3227, "
        "turnover 53.77x/yr; failed Sharpe >= 0.75, t >= 2 and double-cost bars.",
        "Short the top third / long the bottom third of 7-day Funding Information Ratio on the top-50 liquid perps, "
        "inverse-vol weighted, 5 % coin cap, BTC-beta hedge, 7-tranche glide, 4.5 bp taker + 2/6 bp slippage, HL funding paid.",
        "Same FIR book with the full stack: cross-venue (Binance + HL) funding consensus, 14-tranche glide and a 0.25 % "
        "no-trade band, vol-adaptive coin stop, regime throttle, BOCPD/conformal sizing on the book's own P&L, cascade "
        "veto, real-tape-anchored ALO saving and the Center Book credit.",
        "Cross-venue funding consensus plus a turnover cut (14-tranche glide + 0.25 % band), because costs, not "
        "signal, killed it (double-cost Sharpe -0.32 at 54x/yr).",
        dev_window=("2024-02-01", "2025-11-30"), locked_holdout="2025-12-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.orthogonal_factors", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 143",
        "Dev 2023-06-13..2025-06-30: net Sharpe 0.3973, max DD 31.77 %, NW t 0.591, beats control by +3.04 sd; failed "
        "Sharpe >= 0.75, DD < 20 % and t >= 2 bars.",
        "50/50 cross-sectional z of 28-day residual-momentum IR and 30-day idiosyncratic low-vol (lagged 60-day BTC/ETH "
        "two-factor OLS residuals), long top third / short bottom third, inverse vol, 5 % cap, 7-tranche glide, 0.25 % band.",
        "Vol-normalised residuals, 14-tranche glide, 0.5 % band, plus the full stack.",
        "Volatility-normalised residualisation (residuals divided by trailing idio vol) and a doubled turnover penalty, "
        "because its 31.8 % drawdown came from high-vol residual names.",
        dev_window=("2023-06-13", "2025-06-30"), locked_holdout="2025-07-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.carry_maker24", COHORT_HL_EDGE, ROLE_CORE, KIND_EXEC, "docs/HL_EDGE.md 145",
        "Real HL tape, 258 windows: mean saving -0.189 bp (t -0.246), median +5.149 bp; the right-tail chase into fast "
        "rallies wiped out the mean. Failed mean > 1.5 bp, t >= 2, both sides positive.",
        "24-hour post-only ALO at the touch, re-peg after a 15 bp adverse drift up to 24 times, taker sweep at the deadline.",
        "Same 24-hour ALO with a causal VPIN / cascade / changepoint gate (take immediately when toxic), a 25 bp hard "
        "arrival-anchored abort, at most 6 re-pegs, and mid-window toxicity sweeps.",
        "Bounded chase plus a toxicity gate, because the loss came from adverse-selection tail windows, not from the median window.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="real-tape bar; no price holdout registered"),
    ArchivedSpec(
        "strategies.spot_perp_basis", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 146",
        "Dev 2022-03-01..2024-12-31: net Sharpe 0.3083, max DD 11.89 %, double-cost Sharpe -0.3955, turnover 59.65x/yr; "
        "a weak orthogonal basis signal (+2.05 sd over control) eaten by turnover.",
        "Cross-sectional residual of 7-day unclamped log basis ln(perp/spot) on 7-day funding, long discounted / short rich, "
        "top 100 liquid, scale-matched coins, inverse vol, 5 % cap, 7-tranche glide.",
        "14-day funding-adjusted basis residual, 14-tranche glide, 0.25 % band, plus the full stack.",
        "Funding-adjusted 14-day basis and a turnover cut (60x/yr was the killer). HIP-3 and session calendars do not apply "
        "to 24/7 Binance crypto basis.",
        dev_window=("2022-03-01", "2024-12-31"), locked_holdout="2025-01-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.xyz_clientele_tug", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 147",
        "Dev 2007-01-03..2018-12-31 (63 stocks): net Sharpe -0.7514 at 10 bp/side, growth-mode 3 bp -0.4102, max DD "
        "42.07 %; the registered sign loses money for 12 years.",
        "Long top third / short bottom third of 20-session sum(intraday - overnight) log return, $50M liquidity floor, "
        "inverse vol, 5 % cap, 5-session tranches, 10 bp/side standard builder cost, symmetric 5.48 %/yr funding.",
        "Same registered sign (never flipped without a new registration) on HIP-3 growth-mode fees (3 bp/side), NYSE "
        "session calendar, equal-weight-index regime throttle, BOCPD/conformal and cascade veto.",
        "HIP-3 Growth Mode 90 % fee cut and NYSE session calendar. The sign stays as registered.",
        dev_window=("2007-01-03", "2018-12-31"), locked_holdout="2019-01-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.l1_qp_optimizer", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 148",
        "Dev 2022-03-01..2024-12-31: QP net Sharpe -1.6074, max DD 60.17 % vs equal-risk baseline +0.3209; Markowitz "
        "estimation error rotated into low-vol pairs with no carry (DeMiguel-Garlappi-Uppal).",
        "Daily L1-turnover-penalised mean-variance QP (Ledoit-Wolf covariance, gamma 12, lambda_tc 2.5, 5 % cap, gross 1.0, "
        "dollar-neutral) on cross-sectional carry alpha.",
        "Same penalised QP on a diagonal (volatility-normalised) risk model, plus the full stack.",
        "Replace the estimated covariance with a diagonal volatility-normalised risk model, which removes the "
        "estimation-error amplification diagnosed in HL_EDGE 148. Unlock-dilution alpha is not reloaded, so the alpha is carry only.",
        dev_window=("2022-03-01", "2024-12-31"), locked_holdout="2025-01-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.carry_maker_bounded", COHORT_HL_EDGE, ROLE_CORE, KIND_EXEC, "docs/HL_EDGE.md 149",
        "Real HL tape, 336 windows: mean saving -0.366 bp (t -0.766), 5-minute markout -4.142 bp, CVaR-5 % -22.8 bp; "
        "beat unbounded chasing by +1.597 bp but still lost to an immediate taker.",
        "4-hour post-only ALO, at most 2 re-pegs of 5 bp, a 15 bp arrival-anchored abort to taker, a taker sweep at the deadline.",
        "Bounded ALO with the causal VPIN / cascade / changepoint arrival gate, a 10 bp abort and mid-window toxicity sweeps.",
        "A toxicity-aware arrival gate, because unconditional resting quotes absorbed the adverse-selection markout.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="real-tape bar; no price holdout registered"),
    ArchivedSpec(
        "strategies.funding_dispersion_carry", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 150",
        "Dev 2022-03-01..2024-12-31: net Sharpe -0.0381 vs unscaled carry +0.2723; the dispersion scaler anti-timed carry "
        "by loading into crowded liquidation regimes and lost to its random-timing control.",
        "1-day-lagged 7-day funding carry (short top / long bottom third), inverse vol, 5 % cap, 7-tranche glide, scaled by "
        "the EMA-14 cross-sectional funding dispersion ramp [6 %, 18 %]/yr with hysteresis.",
        "The dispersion scaler is removed (it was the diagnosed defect) and replaced by the regime / stress gate, with a "
        "14-tranche glide and the full stack.",
        "Swap the anti-timing dispersion scaler for the pre-registered regime / stress gate. A cross-venue rank is not "
        "possible here: HL funding history starts 2024-01, inside a 2022-2024 window.",
        dev_window=("2022-03-01", "2024-12-31"), locked_holdout="2025-01-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    ArchivedSpec(
        "strategies.low_turnover_blend", COHORT_HL_EDGE, ROLE_CORE, KIND_BOOK, "docs/HL_EDGE.md 151",
        "Dev 2022-03-01..2024-12-31: net Sharpe +0.2150, max DD 10.14 %, turnover 7.31x/yr, double-cost -0.0552; too weak "
        "for the 0.80 Sharpe and t >= 2 bars.",
        "Risk-parity netted blend of slow 14-day lagged carry and slow 60/120-day vol-managed trend + Donchian, 8 % vol "
        "target, vol-spike de-risking, 5 %->12 % drawdown throttle, 0.4 % band.",
        "Trend sleeve on BTC-residualised (orthogonal) returns, 0.6 % band, plus the full stack.",
        "Orthogonalise the trend sleeve to BTC and widen the turnover penalty, so the two sleeves stop sharing market beta.",
        dev_window=("2022-03-01", "2024-12-31"), locked_holdout="2025-01-01..2026-09-30 (" + _HL142_151_HOLD + ")"),
    # ---------------- Cohort 2: Throne 7 ----------------
    ArchivedSpec(
        "throne.strategies.breakout_strategy", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "Default cannot trade (stop and TP1 both 2 ATR, R:R 1.0 < its 1.2 gate); rr125 repair: 10,079 trades, net -0.136 R, "
        "t -12.2 after 13 bp round trip.",
        "Consolidation (20-bar range < 4 ATR) breakout with a 1 ATR bar and 2x volume, stop 2 ATR, target 2.5 ATR (rr125 "
        "repair), next-open taker fills, 13 bp round trip.",
        "Same breakout entry as an ALO maker limit, 4x ATR initial and trailing stop with no fixed target, regime / "
        "BOCPD sizing, VPIN / cascade entry veto.",
        "Let breakouts run on a 4x ATR trail, because a 2.5 ATR fixed target capped the winners while 13 bp was paid on every scratch.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.liquidity_sweep", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "8,823 trades, win 38.8 %, gross -0.031 R, net -0.179 R, t -13.8.",
        "Sweep of the 20-bar swing low/high with a reclaim close, wick >= 2x body and 2x volume; stop 0.5 ATR beyond the "
        "sweep extreme, target 1.5 R.",
        "Same sweep entry as ALO maker, 4x ATR stop and trail (target kept at its original price), regime / BOCPD sizing, toxicity veto.",
        "Widen the stop out of the noise band and veto sweeps that print inside toxic or cascading flow.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.mean_reversion_strategy", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "59 trades, win 25.4 %, net -0.496 R, t -3.4.",
        "Z-score(20) <= -2 with RSI < 30, ADX < 25 and >= 1.5 ATR from EMA20 (mirror for shorts); stop 1.5 ATR beyond the "
        "extreme, target EMA20 (>= 1 R).",
        "Same reversion entry as ALO maker, 4x ATR stop and trail (target kept), regime / BOCPD sizing, cascade veto.",
        "Block reversion entries during cascades, which is when an oversold print keeps falling.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.momentum_strategy", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "6,788 trades, gross +0.067 R, net -0.001 R, t -0.05 (closest of seven); +14 % in 2024, -17 % in 2025, 50 % DD.",
        "EMA21 > EMA55 with ADX > 20, plus >= 2 of {ROC(10) > 1.5 %, ROC acceleration > 0.3, RSI 45-70 rising, volume > "
        "1.8x}; stop at the 8-bar swing - 1.5 ATR, target 1.5 R.",
        "Same momentum entry as ALO maker, 4x ATR trail with no fixed target, regime / BOCPD sizing, toxicity veto.",
        "Ride momentum on a 4x ATR trail, because the gross +0.067 R edge was consumed by a 1.5 R cap and taker cost.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.scalping_strategy", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "24,702 trades, win 51.5 %, gross +0.031 R, net -0.130 R, t -20.3.",
        "SuperTrend(22, 3) and EMA20 > EMA50 alignment with a strong-body candle, RSI 35-65 and volume >= 0.8x; stop "
        "SuperTrend - 0.5 ATR, target 1 R.",
        "Same scalp entry as ALO maker (entry and target), 4x ATR stop, regime / BOCPD sizing, VPIN veto.",
        "Maker-only entries and exits, because 13 bp a round trip is about 0.16 R per scalp.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.sr_fibo_wrapper", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "17,239 trades, win 36.6 %, net -0.316 R, t -30.8 (worst of seven).",
        "Touch of 100-bar support/resistance or the 61.8 % Fibonacci retracement of the 50-bar swing with a rejection "
        "wick and RSI confirmation; stop 0.5 ATR beyond the level, target 1.5 R.",
        "Same level entry as ALO maker, 4x ATR stop and trail (target kept), regime / BOCPD sizing, cascade veto.",
        "Stops outside the noise band, so a level test is not stopped out by the test itself.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    ArchivedSpec(
        "throne.strategies.trend_continuation", COHORT_THRONE, ROLE_CORE, KIND_DIR, "docs/THRONE_AUDIT.md (cluster 30)",
        "7,325 trades, win 39.9 %, gross -0.001 R, net -0.201 R, t -14.0.",
        "EMA21 > EMA55 > EMA100 stack, rising EMA21, ADX > 22, a >= 2 ATR impulse in 30 bars, then a pullback touch of "
        "EMA21 with 1.3x volume; stop at the 5-bar low - 0.5 ATR, target 1.5 R.",
        "Same continuation entry as ALO maker, 4x ATR trail with no fixed target, regime / BOCPD sizing, toxicity veto.",
        "Trail continuation trades instead of capping them at 1.5 R.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="2026-01-01.. (Throne cluster 30 holdout, refused)"),
    # ---------------- Cohort 3: HL market making ----------------
    ArchivedSpec(
        "strategies.hl_mm.policy", COHORT_HL_MM, ROLE_CORE, KIND_MM, "docs/research/mm/REPORT.md",
        "FAIL on all four families (growth HIP-3, standard HIP-3, HL core, 1 s tape): residual adverse selection beat the "
        "one-tick half-spread at every fee tier, even at zero maker fee.",
        "Quote both sides at the touch around the microprice with inventory skew (cap 4 quote sizes), 1.5 bp HL core maker "
        "fee, fills only on trade-through.",
        "Vol-scaled quotes (edge = maker fee + adverse-selection haircut + 0.5 sigma), VPIN-skewed side pulls, cascade "
        "and changepoint pauses, regime-scaled size.",
        "Quote outside the adverse-selection band and pull the side that toxic flow is about to run over.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="hl_mm holdout tape days stay unopened"),
    ArchivedSpec(
        "strategies.hl_mm.paper", COHORT_HL_MM, ROLE_PAPER, KIND_COMPANION, "docs/research/mm/REPORT.md",
        "Archived with the engine: the registered study failed on every family.",
        "Paper adapter only: virtual quotes on live public feeds through the conservative fill rule.",
        "No separate upgrade: it inherits the engine's verdict.", "None (harness twin).",
        linked_core="strategies.hl_mm.policy"),
    ArchivedSpec(
        "strategies.hl_mm.study", COHORT_HL_MM, ROLE_STUDY, KIND_COMPANION, "docs/research/mm/REPORT.md",
        "The registered grid, controls and bar failed on all four families; holdout not opened.",
        "Study harness only: grid, controls and statistics.",
        "No separate upgrade: it inherits the engine's verdict.", "None (harness twin).",
        linked_core="strategies.hl_mm.policy"),
    # ---------------- Cohort 4: gold SAR & stop grid ----------------
    ArchivedSpec(
        "gold_sar.engine", COHORT_GOLD_GRID, ROLE_CORE, KIND_SAR, "docs/research/gold_sar/REPORT.md",
        "No cell passes on any venue: the video edge was a fill-at-trigger-tick artifact, and on percentage-fee venues a "
        "5 bp taker is 7x the $0.30 stop. All 216 Binance USD-M settings lose (best Sharpe -5.5).",
        "Always-in stop-and-reverse with a tight 1.5x ATR(14) trailing stop on 5-minute PAXG, Binance USD-M taker 5 bp + 2 bp slippage.",
        "4x ATR trailing stop-and-reverse on HL PAXG (4.5 bp taker; reversals stay takers), London/NY session filter, "
        "PAXG MA200 regime and BOCPD sizing, cascade flattening.",
        "4x ATR + session/regime filter, because the tight stop guaranteed a fee-sized loss on every reversal.",
        dev_window=("2024-06-01", "2026-06-30"), locked_holdout="2026-07-01.. (gold_sar holdouts unopened)"),
    ArchivedSpec(
        "gold_sar.study", COHORT_GOLD_GRID, ROLE_STUDY, KIND_COMPANION, "docs/research/gold_sar/REPORT.md",
        "Every registered cell failed its development bar; no holdout opened.",
        "Study harness only: 216-point grid, plateau, walk-forward, PBO, DSR, controls.",
        "No separate upgrade: it inherits the engine's verdict.", "None (harness twin).",
        linked_core="gold_sar.engine"),
    ArchivedSpec(
        "strategies.stopgrid", COHORT_GOLD_GRID, ROLE_CORE, KIND_GRID, "docs/research/stopgrid/REPORT.md",
        "Lost on every venue after costs; 314 of 7,938 runs net positive (4 %); walk-forward selection lost out of sample "
        "everywhere. Short-horizon HL moves mean-revert (continuation 0.30-0.47).",
        "Two-sided buy-stop / sell-stop ladder, 8 bp step, 10 levels a side, lots doubling every two levels, +2-step "
        "maker take-profit, no stop, reset when flat, taker stop fills at the adverse open.",
        "Vol-scaled step (1x ATR(14)), 5 levels, flat sizing, a 4x ATR stack trail, BOCPD trend-break and cascade pause "
        "on new ladders, regime-scaled size.",
        "Vol-scaled grid spacing, flat sizing (no martingale) and a changepoint pause.",
        dev_window=("2024-01-01", "2025-12-31"), locked_holdout="registered stopgrid tape days; M1 2026 holdout untouched"),
    ArchivedSpec(
        "strategies.stopgrid_study", COHORT_GOLD_GRID, ROLE_STUDY, KIND_COMPANION, "docs/research/stopgrid/REPORT.md",
        "No variant survived walk-forward selection; PBO near zero only because the least-losing configs stay least-losing.",
        "Study harness only: 567-configuration sweep, walk-forward, DSR/PBO, controls.",
        "No separate upgrade: it inherits the engine's verdict.", "None (harness twin).",
        linked_core="strategies.stopgrid"),
)

SPEC_BY_ID: Mapping[str, ArchivedSpec] = MappingProxyType({s.strategy_id: s for s in ARCHIVED_SPECS})
CORE_SPECS: tuple[ArchivedSpec, ...] = tuple(s for s in ARCHIVED_SPECS if s.role == ROLE_CORE)
COMPANION_SPECS: tuple[ArchivedSpec, ...] = tuple(s for s in ARCHIVED_SPECS if s.role != ROLE_CORE)
NEW_TRIALS_PER_CORE: int = len(CONFIG_FAMILY) - 1  # the legacy re-run replicates an already-counted trial
# A first pilot used a pure 4x ATR stop on the 7 Throne rules. It tightened momentum's swing stops, contradicting
# the upgrade's intent, so the rule became max(4x ATR, legacy stop). The 7 discarded pilot variants still count.
DISCARDED_PILOT_TRIALS: int = 7
N_TRIALS_EFFECTIVE: int = REGISTRY_TRIALS + NEW_TRIALS_PER_CORE * len(CORE_SPECS) + DISCARDED_PILOT_TRIALS


def _validate_catalogue() -> None:
    ids = {s.strategy_id for s in ARCHIVED_SPECS}
    if len(ids) != len(ARCHIVED_SPECS):
        raise ResurrectionLabError("CATALOGUE_DUPLICATE", "duplicate strategy id in ARCHIVED_SPECS")
    if ids != set(CLOSED_STRATEGY_IDS):
        raise ResurrectionLabError(
            "CATALOGUE_DRIFT",
            f"lab ids differ from the registry's closed set: missing={sorted(set(CLOSED_STRATEGY_IDS) - ids)} "
            f"extra={sorted(ids - set(CLOSED_STRATEGY_IDS))}",
        )
    for s in ARCHIVED_SPECS:
        row = CURATED_CATALOG.get(s.catalog_key)
        if row is None or row.status != STATUS_CLOSED:
            raise ResurrectionLabError("CATALOGUE_DRIFT", f"{s.strategy_id} is not CLOSED_FAILED_ARCHIVED in the registry")
        if s.role != ROLE_CORE and s.linked_core not in SPEC_BY_ID:
            raise ResurrectionLabError("CATALOGUE_DRIFT", f"{s.strategy_id} links to unknown core {s.linked_core}")


_validate_catalogue()


# ---------------------------------------------------------------------------
# Data containers (research floats; never reported raw)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DailyPanel:
    """Daily UTC panel. Rows are UTC days (bar open label); columns are symbols."""

    panel_id: str
    dates: np.ndarray  # datetime64[D], strictly ascending
    symbols: tuple[str, ...]
    close: np.ndarray  # T x N, NaN where not listed
    qvol: np.ndarray  # T x N quote volume (USD)
    funding: np.ndarray  # T x N daily funding sum, long pays positive
    spot: np.ndarray | None = None  # T x N matched spot close
    hl_funding: np.ndarray | None = None  # T x N Hyperliquid daily funding sum
    origin: str = DATA_ORIGIN_SYNTH
    source: str = ""
    fallback_reason: str = ""


@dataclass(frozen=True)
class StockPanel:
    panel_id: str
    dates: np.ndarray  # datetime64[D] NYSE sessions
    symbols: tuple[str, ...]
    close: np.ndarray  # total-return adjusted close
    raw: np.ndarray  # split-adjusted raw close
    open: np.ndarray  # split-adjusted open
    usd: np.ndarray  # dollar volume
    origin: str = DATA_ORIGIN_SYNTH
    source: str = ""
    fallback_reason: str = ""


@dataclass(frozen=True)
class BarSeries:
    symbol: str
    t_ms: np.ndarray  # int64 bar-open time, UTC ms
    bar_ms: int
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    qvol: np.ndarray
    tbq: np.ndarray | None  # taker-buy quote volume, None when the source has none

    @property
    def n(self) -> int:
        return int(self.close.shape[0])


@dataclass(frozen=True)
class IntradayPanel:
    panel_id: str
    bar_ms: int
    series: tuple[BarSeries, ...]
    origin: str = DATA_ORIGIN_SYNTH
    source: str = ""
    fallback_reason: str = ""

    def get(self, symbols: Sequence[str]) -> tuple[BarSeries, ...]:
        want = set(symbols)
        return tuple(s for s in self.series if s.symbol in want)


@dataclass(frozen=True)
class DailySeries:
    series_id: str
    dates: np.ndarray  # datetime64[D]
    close: np.ndarray
    origin: str = DATA_ORIGIN_SYNTH
    source: str = ""


@dataclass(frozen=True)
class MarketData:
    crypto_daily: DailyPanel
    stocks: StockPanel
    throne_15m: IntradayPanel
    exec_5m: IntradayPanel
    gold_5m: IntradayPanel
    btc_daily: DailySeries
    real_windows: bool  # True when real data drives the panels: clip to registered dev windows


THRONE_COINS: tuple[str, ...] = ("ADA", "AVAX", "BNB", "BTC", "DOGE", "ETH", "LINK", "SOL", "SUI", "XRP")
EXEC_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE", "AVAX", "SUI", "LINK")
MM_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL")
GRID_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL")

_DAILY_LOAD_START = "2021-06-01"
_DAILY_LOAD_END = "2025-11-30"  # latest registered dev end among the daily books (HL_EDGE 142)
_STOCK_LOAD_END = "2018-12-31"  # HL_EDGE 147 dev end; 2019+ is its sealed holdout
_M1_START = "2024-01-01"
_M1_END = "2025-12-31 23:59:59"  # Throne cluster 30 refuses 2026; every m1 user stops here too
_GOLD_START = "2024-06-01"
_GOLD_END = "2026-06-30 23:59:59"  # gold_sar holdouts start 2026-07-01
_BTC_DAILY_END = "2025-12-31"


def resolve_data_dir(data_dir: Path | str | None = None) -> Path:
    """``data_dir`` or ``<repo>/data``. Never a hard-coded host path."""
    if data_dir is None:
        return Path(__file__).resolve().parents[1] / "data"
    if isinstance(data_dir, bool) or not isinstance(data_dir, (str, Path)):
        raise ResurrectionLabError("BAD_DATA_DIR", "data_dir must be a str, a Path or None")
    if isinstance(data_dir, str) and not data_dir.strip():
        raise ResurrectionLabError("BAD_DATA_DIR", "data_dir must not be empty")
    return Path(data_dir)


def _safe_files(directory: Path, pattern: str) -> list[Path]:
    if not directory.is_dir() or directory.is_symlink():
        return []
    return sorted(p for p in directory.glob(pattern) if p.is_file() and not p.is_symlink())


def _naive_utc_index(index: Any) -> Any:
    import pandas as pd

    idx = pd.DatetimeIndex(pd.to_datetime(index))
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx


def _finite_positive(arr: np.ndarray) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64).copy()
    a[~np.isfinite(a) | (a <= 0)] = np.nan
    return a


def _load_crypto_daily(root: Path) -> DailyPanel | None:
    """data/universe (Binance USD-M close, qvol, daily funding) + binance_spot + HL hourly funding."""
    import pandas as pd

    files = _safe_files(root / "universe", "*USDT.parquet")
    if not files:
        return None
    closes: dict[str, Any] = {}
    qvols: dict[str, Any] = {}
    funds: dict[str, Any] = {}
    for p in files:
        try:
            df = pd.read_parquet(p, columns=["close", "qvol", "funding"])
        except (OSError, ValueError, KeyError):
            continue
        df.index = _naive_utc_index(df.index).normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index().loc[_DAILY_LOAD_START:_DAILY_LOAD_END]
        if len(df) < 30:
            continue
        closes[p.stem] = df["close"].astype("float64")
        qvols[p.stem] = df["qvol"].astype("float64")
        funds[p.stem] = df["funding"].astype("float64")
    if len(closes) < 12:
        return None
    c = pd.DataFrame(closes)
    dates = pd.date_range(c.index.min(), c.index.max(), freq="D")
    c = c.reindex(dates)
    symbols = tuple(c.columns)
    q = pd.DataFrame(qvols).reindex(index=dates, columns=symbols)
    f = pd.DataFrame(funds).reindex(index=dates, columns=symbols)
    close = _finite_positive(c.to_numpy())
    qvol = q.to_numpy(dtype=np.float64)
    qvol[~np.isfinite(qvol) | (qvol < 0)] = np.nan
    fund = f.to_numpy(dtype=np.float64)
    fund[~np.isfinite(fund)] = 0.0
    fund[np.isnan(close)] = 0.0

    spot_cols: dict[str, Any] = {}
    for sym in symbols:
        sp = root / "binance_spot" / f"{sym}.parquet"
        if not sp.is_file() or sp.is_symlink():
            continue
        try:
            sdf = pd.read_parquet(sp, columns=["close"])
        except (OSError, ValueError, KeyError):
            continue
        sdf.index = _naive_utc_index(sdf.index).normalize()
        sdf = sdf[~sdf.index.duplicated(keep="last")].sort_index()
        spot_cols[sym] = sdf["close"].astype("float64")
    spot = None
    if spot_cols:
        spot = _finite_positive(pd.DataFrame(spot_cols).reindex(index=dates, columns=symbols).to_numpy())

    hl_cols: dict[str, Any] = {}
    for p in _safe_files(root / "funding", "hyperliquid_*.parquet"):
        sym = p.stem[len("hyperliquid_"):] + "USDT"
        if sym not in closes:
            continue
        try:
            hdf = pd.read_parquet(p, columns=["rate"])
        except (OSError, ValueError, KeyError):
            continue
        idx = _naive_utc_index(hdf.index)
        # A settlement at T pays the hour [T-1h, T): attribute it to the UTC day of T - 1 ms.
        day = (idx - pd.Timedelta(milliseconds=1)).floor("D")
        rates = pd.Series(hdf["rate"].to_numpy(dtype=np.float64), index=day)
        rates = rates[np.isfinite(rates.to_numpy())]
        hl_cols[sym] = rates.groupby(level=0).sum()
    hl = None
    if hl_cols:
        hl = pd.DataFrame(hl_cols).reindex(index=dates, columns=symbols).to_numpy(dtype=np.float64)

    return DailyPanel(
        "crypto_daily", dates.to_numpy().astype("datetime64[D]"), symbols, close, qvol, fund, spot, hl,
        DATA_ORIGIN_REAL, "data/universe + data/binance_spot + data/funding/hyperliquid_*",
    )


def _load_stocks(root: Path) -> StockPanel | None:
    import pandas as pd

    files = _safe_files(root / "events" / "stocks", "*.parquet")
    if not files:
        return None
    cols: dict[str, dict[str, Any]] = {"close": {}, "raw": {}, "open": {}, "usd": {}}
    for p in files:
        try:
            df = pd.read_parquet(p, columns=["close", "raw", "open", "usd"])
        except (OSError, ValueError, KeyError):
            continue
        df.index = _naive_utc_index(df.index).normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index().loc[:_STOCK_LOAD_END]
        if len(df) < 60:
            continue
        for k in cols:
            cols[k][p.stem] = df[k].astype("float64")
    if len(cols["close"]) < 12:
        return None
    c = pd.DataFrame(cols["close"]).sort_index()
    dates = c.index
    symbols = tuple(c.columns)

    def _arr(k: str) -> np.ndarray:
        return pd.DataFrame(cols[k]).reindex(index=dates, columns=symbols).to_numpy(dtype=np.float64)

    usd = _arr("usd")
    usd[~np.isfinite(usd) | (usd < 0)] = np.nan
    return StockPanel(
        "us_stocks_daily", dates.to_numpy().astype("datetime64[D]"), symbols,
        _finite_positive(_arr("close")), _finite_positive(_arr("raw")), _finite_positive(_arr("open")), usd,
        DATA_ORIGIN_REAL, "data/events/stocks (xyz single-stock perp proxy, HL_EDGE 147 data)",
    )


def _bars_from_frame(symbol: str, df: Any, bar_ms: int, has_tbq: bool) -> BarSeries | None:
    o = df["open"].to_numpy(dtype=np.float64)
    h = df["high"].to_numpy(dtype=np.float64)
    lo = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    qv = df["qvol"].to_numpy(dtype=np.float64)
    ok = (np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & np.isfinite(c) & np.isfinite(qv)
          & (o > 0) & (h > 0) & (lo > 0) & (c > 0) & (h >= lo) & (qv >= 0))
    tb = None
    if has_tbq:
        tb = df["tbq"].to_numpy(dtype=np.float64)
        ok &= np.isfinite(tb) & (tb >= 0)
    if int(ok.sum()) < 500:
        return None
    t_ms = (df.index.to_numpy().astype("datetime64[ms]").astype(np.int64))[ok]
    hi = np.maximum.reduce([h[ok], o[ok], c[ok]])
    lw = np.minimum.reduce([lo[ok], o[ok], c[ok]])
    tbq = None
    if tb is not None:
        tbq = np.minimum(tb[ok], qv[ok])
    return BarSeries(symbol, t_ms, bar_ms, o[ok], hi, lw, c[ok], qv[ok], tbq)


def _resample(df: Any, minutes: int) -> Any:
    import pandas as pd

    g = df.resample(f"{minutes}min", label="left", closed="left")
    out = pd.DataFrame({
        "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(), "close": g["close"].last(),
        "qvol": g["qvol"].sum(), "tbq": g["tbq"].sum(),
    })
    return out.dropna(subset=["open", "high", "low", "close"])


def _load_m1_panels(root: Path) -> tuple[IntradayPanel | None, IntradayPanel | None]:
    """data/m1/<COIN>.parquet (Binance 1-minute bars with taker-buy quote volume) -> 15m and 5m bars."""
    import pandas as pd

    s15: list[BarSeries] = []
    s5: list[BarSeries] = []
    for coin in THRONE_COINS:
        p = root / "m1" / f"{coin}.parquet"
        if not p.is_file() or p.is_symlink():
            continue
        try:
            df = pd.read_parquet(p, columns=["open", "high", "low", "close", "qvol", "tbq"])
        except (OSError, ValueError, KeyError):
            continue
        df.index = _naive_utc_index(df.index)
        df = df[~df.index.duplicated(keep="last")].sort_index().loc[_M1_START:_M1_END].astype("float64")
        if len(df) < 10_000:
            continue
        b15 = _bars_from_frame(coin, _resample(df, 15), 15 * 60_000, True)
        if b15 is not None:
            s15.append(b15)
        if coin in EXEC_COINS:
            b5 = _bars_from_frame(coin, _resample(df, 5), 5 * 60_000, True)
            if b5 is not None:
                s5.append(b5)
    src = "data/m1 (Binance 1m bars incl. taker-buy volume), resampled"
    p15 = IntradayPanel("throne_15m", 15 * 60_000, tuple(s15), DATA_ORIGIN_REAL, src) if len(s15) >= 3 else None
    p5 = IntradayPanel("exec_5m", 5 * 60_000, tuple(s5), DATA_ORIGIN_REAL, src) if len(s5) >= 3 else None
    return p15, p5


def _load_gold_5m(root: Path) -> IntradayPanel | None:
    import pandas as pd

    p = root / "PAXGUSDT_M5.csv"
    if not p.is_file() or p.is_symlink():
        return None
    try:
        df = pd.read_csv(p, usecols=["time", "open", "high", "low", "close", "volume"])
    except (OSError, ValueError, KeyError):
        return None
    df.index = _naive_utc_index(df.pop("time"))
    df = df[~df.index.duplicated(keep="last")].sort_index().loc[_GOLD_START:_GOLD_END].astype("float64")
    df["qvol"] = df["volume"] * df["close"]
    b = _bars_from_frame("PAXG", df, 5 * 60_000, False)
    if b is None:
        return None
    return IntradayPanel("gold_5m", 5 * 60_000, (b,), DATA_ORIGIN_REAL, "data/PAXGUSDT_M5.csv (Binance PAXG 5m)")


def _load_btc_daily(root: Path, crypto: DailyPanel | None) -> DailySeries | None:
    import pandas as pd

    p = root / "BTCUSDT_H1.csv"
    if p.is_file() and not p.is_symlink():
        try:
            df = pd.read_csv(p, usecols=["time", "close"])
            idx = _naive_utc_index(df["time"])
            s = pd.Series(df["close"].to_numpy(dtype=np.float64), index=idx).sort_index()
            s = s[~s.index.duplicated(keep="last")]
            daily = s.resample("D").last().dropna().loc[:_BTC_DAILY_END]
            if len(daily) > 400:
                return DailySeries("btc_daily", daily.index.to_numpy().astype("datetime64[D]"),
                                   daily.to_numpy(dtype=np.float64), DATA_ORIGIN_REAL, "data/BTCUSDT_H1.csv daily closes")
        except (OSError, ValueError, KeyError):
            pass
    if crypto is not None and "BTCUSDT" in crypto.symbols:
        j = crypto.symbols.index("BTCUSDT")
        ok = np.isfinite(crypto.close[:, j])
        return DailySeries("btc_daily", crypto.dates[ok], crypto.close[ok, j], crypto.origin, "data/universe/BTCUSDT close")
    return None


# ---------------------------------------------------------------------------
# Deterministic multi-regime CI benchmark (used only when real data is absent)
# ---------------------------------------------------------------------------

_SYNTH_SEED = 34_001
_DAILY_REGIMES: tuple[tuple[int, float, float], ...] = (
    (140, 0.0025, 0.030), (60, -0.0040, 0.045), (30, -0.0120, 0.070), (150, 0.0, 0.028),
    (120, 0.0020, 0.026), (90, -0.0020, 0.035), (170, 0.0015, 0.030),
)


def _regime_path(rng: np.random.Generator, regimes: Sequence[tuple[int, float, float]]) -> np.ndarray:
    return np.concatenate([rng.normal(mu, sd, n) for n, mu, sd in regimes])


def _synthetic_crypto_daily(rng: np.random.Generator) -> tuple[DailyPanel, DailySeries]:
    mkt = _regime_path(rng, _DAILY_REGIMES)
    t_len = mkt.shape[0]
    n = 36
    warm = 260
    warm_mkt = rng.normal(0.001, 0.03, warm)
    beta = rng.uniform(0.6, 1.6, n)
    beta[0], beta[1] = 1.0, 1.1
    ivol = rng.uniform(0.02, 0.05, n)
    ivol[0], ivol[1] = 0.004, 0.012
    f = np.zeros((t_len, n))
    r = np.zeros((t_len, n))
    basis = np.zeros((t_len, n))
    idio_hist = np.zeros((t_len, n))
    base_f = 0.0003
    prev_f = np.full(n, base_f) + rng.normal(0, 0.0002, n)
    prev_b = np.zeros(n)
    for t in range(t_len):
        mom = idio_hist[max(0, t - 20):t].mean(axis=0) if t > 0 else np.zeros(n)
        idio = rng.normal(0, ivol) + 0.02 * mom - 0.4 * (prev_f - base_f)
        idio_hist[t] = idio
        r[t] = beta * mkt[t] + idio
        cum20 = r[max(0, t - 19):t + 1].sum(axis=0)
        ft = base_f + 0.85 * (prev_f - base_f) + 0.004 * cum20 + rng.normal(0, 0.00015, n)
        f[t] = np.clip(ft, -0.003, 0.003)
        prev_f = f[t]
        prev_b = 0.6 * prev_b + 0.5 * (f[t] - base_f) + rng.normal(0, 0.0008, n)
        basis[t] = prev_b
    close = 100.0 * np.exp(np.cumsum(r, axis=0)) * rng.uniform(0.5, 50.0, n)
    close[:, 0] = 30_000.0 * np.exp(np.cumsum(r[:, 0]))
    qvol = (10 ** rng.uniform(5.5, 9.5, n)) * np.exp(np.cumsum(rng.normal(0, 0.03, (t_len, n)), axis=0))
    qvol[:, 0] *= 50.0
    spot = close * np.exp(-basis)
    for j, d in zip((30, 31, 32), (500, 600, 680)):
        close[d:, j] = np.nan
    for j in (33, 34, 35):
        close[:200, j] = np.nan
    qvol[np.isnan(close)] = np.nan
    spot[np.isnan(close)] = np.nan
    f[np.isnan(close)] = 0.0
    hl = np.full((t_len, n), np.nan)
    hl[300:, :25] = f[300:, :25] + rng.normal(0, 0.0001, (t_len - 300, 25))
    dates = np.arange(np.datetime64("2022-01-01"), np.datetime64("2022-01-01") + t_len, dtype="datetime64[D]")
    symbols = tuple(["BTCUSDT", "ETHUSDT"] + [f"S{j:02d}USDT" for j in range(2, n)])
    panel = DailyPanel("crypto_daily", dates, symbols, close, qvol, f, spot, hl, DATA_ORIGIN_SYNTH,
                       "deterministic multi-regime benchmark", "SOURCE_ABSENT")
    warm_close = close[0, 0] * np.exp(-np.cumsum(warm_mkt[::-1]))[::-1]
    btc = np.concatenate([warm_close, close[:, 0]])
    btc_dates = np.arange(dates[0] - warm, dates[-1] + 1, dtype="datetime64[D]")
    return panel, DailySeries("btc_daily", btc_dates, btc, DATA_ORIGIN_SYNTH, "deterministic benchmark")


def _synthetic_stocks(rng: np.random.Generator) -> StockPanel:
    t_len, n = 900, 30
    mkt = _regime_path(rng, ((250, 0.0006, 0.009), (60, -0.003, 0.025), (300, 0.0005, 0.010), (290, 0.0, 0.013)))
    beta = rng.uniform(0.7, 1.4, n)
    r_on = 0.4 * beta * mkt[:, None] + rng.normal(0, 0.006, (t_len, n))
    r_id = 0.6 * beta * mkt[:, None] + rng.normal(0, 0.010, (t_len, n))
    r_id[1:] += -0.05 * r_on[:-1]
    tot = r_on + r_id
    close = 50.0 * np.exp(np.cumsum(tot, axis=0)) * rng.uniform(0.3, 6.0, n)
    prev = np.vstack([close[0] / np.exp(tot[0]), close[:-1]])
    open_ = prev * np.exp(r_on)
    raw = open_ * np.exp(r_id)
    usd = (10 ** rng.uniform(7.6, 9.8, n)) * np.exp(rng.normal(0, 0.2, (t_len, n)))
    start = np.datetime64("2012-01-02")
    days = np.busday_offset(start, np.arange(t_len), roll="forward")
    return StockPanel("us_stocks_daily", days.astype("datetime64[D]"), tuple(f"STK{j:02d}" for j in range(n)),
                      close, raw, open_, usd, DATA_ORIGIN_SYNTH, "deterministic multi-regime benchmark", "SOURCE_ABSENT")


def _synthetic_bars(rng: np.random.Generator, symbol: str, n: int, bar_ms: int, start_ms: int,
                    base_px: float, vol: float, with_tbq: bool) -> BarSeries:
    seg = n // 6
    parts = []
    for k, (mu, sd, ar) in enumerate(((0.6, 1.0, 0.0), (0.0, 0.8, -0.35), (-1.2, 2.2, 0.15),
                                      (-0.4, 1.1, 0.0), (0.0, 0.7, -0.40), (0.5, 1.0, 0.05))):
        m = seg if k < 5 else n - 5 * seg
        e = rng.normal(0, sd * vol, m)
        x = np.empty(m)
        prev = 0.0
        for i in range(m):
            prev = ar * prev + e[i]
            x[i] = prev
        parts.append(x + mu * vol * 0.08)
    r = np.concatenate(parts)
    close = base_px * np.exp(np.cumsum(r))
    open_ = np.concatenate([[base_px], close[:-1]]) * np.exp(rng.normal(0, vol * 0.05, n))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, vol * 0.6, n)))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, vol * 0.6, n)))
    z = r / vol
    qvol = 1e6 * np.exp(rng.normal(0, 0.3, n)) * (1.0 + 2.0 * np.abs(z))
    tbq = None
    if with_tbq:
        tbq = qvol * np.clip(0.5 + 0.35 * np.tanh(z) + rng.normal(0, 0.05, n), 0.02, 0.98)
    t_ms = start_ms + bar_ms * np.arange(n, dtype=np.int64)
    return BarSeries(symbol, t_ms, bar_ms, open_, high, low, close, qvol, tbq)


def _synthetic_market(seed: int = _SYNTH_SEED) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    crypto, btc = _synthetic_crypto_daily(rng)
    stocks = _synthetic_stocks(rng)
    start_ms = int(np.datetime64("2022-06-01T00:00", "ms").astype(np.int64))
    px = {"BTC": 30_000.0, "ETH": 1_800.0, "SOL": 40.0}
    s15 = tuple(_synthetic_bars(rng, c, 6_000, 15 * 60_000, start_ms, px[c], 0.004, True) for c in MM_COINS)
    s5 = tuple(_synthetic_bars(rng, c, 9_000, 5 * 60_000, start_ms, px[c], 0.0022, True) for c in MM_COINS)
    gold = (_synthetic_bars(rng, "PAXG", 9_000, 5 * 60_000, start_ms, 1_900.0, 0.0011, False),)
    label = "deterministic multi-regime benchmark"
    return {
        "crypto_daily": crypto,
        "btc_daily": btc,
        "stocks": stocks,
        "throne_15m": IntradayPanel("throne_15m", 15 * 60_000, s15, DATA_ORIGIN_SYNTH, label, "SOURCE_ABSENT"),
        "exec_5m": IntradayPanel("exec_5m", 5 * 60_000, s5, DATA_ORIGIN_SYNTH, label, "SOURCE_ABSENT"),
        "gold_5m": IntradayPanel("gold_5m", 5 * 60_000, gold, DATA_ORIGIN_SYNTH, label, "SOURCE_ABSENT"),
    }


def load_market_data(data_dir: Path | str | None = None) -> MarketData:
    """Real local data where present (read-only); the deterministic benchmark for any absent panel."""
    root = resolve_data_dir(data_dir)
    present = root.is_dir() and not root.is_symlink()
    crypto = _load_crypto_daily(root) if present else None
    stocks = _load_stocks(root) if present else None
    t15, e5 = _load_m1_panels(root) if present else (None, None)
    gold = _load_gold_5m(root) if present else None
    btc = _load_btc_daily(root, crypto) if present else None
    loaded = (crypto, stocks, t15, e5, gold, btc)
    synth: dict[str, Any] = _synthetic_market() if any(x is None for x in loaded) else {}
    any_real = any(x is not None for x in (crypto, stocks, t15, e5, gold))
    return MarketData(
        crypto_daily=crypto if crypto is not None else synth["crypto_daily"],
        stocks=stocks if stocks is not None else synth["stocks"],
        throne_15m=t15 if t15 is not None else synth["throne_15m"],
        exec_5m=e5 if e5 is not None else synth["exec_5m"],
        gold_5m=gold if gold is not None else synth["gold_5m"],
        btc_daily=btc if btc is not None else synth["btc_daily"],
        real_windows=any_real,
    )


# ---------------------------------------------------------------------------
# Causal indicator kernels (pure; value at t uses inputs at or before t only)
# ---------------------------------------------------------------------------


def _pd() -> Any:
    import pandas as pd

    return pd


def _frame(x: np.ndarray) -> Any:
    pd = _pd()
    return pd.DataFrame(x) if x.ndim == 2 else pd.Series(x)


def _roll(x: np.ndarray, w: int, how: str, minp: int | None = None, q: float = 0.5) -> np.ndarray:
    r = _frame(x).rolling(w, min_periods=minp if minp is not None else w)
    if how == "mean":
        out = r.mean()
    elif how == "std":
        out = r.std(ddof=1)
    elif how == "sum":
        out = r.sum()
    elif how == "max":
        out = r.max()
    elif how == "min":
        out = r.min()
    elif how == "median":
        out = r.median()
    elif how == "quantile":
        out = r.quantile(q)
    else:  # pragma: no cover - programming error
        raise ValueError(how)
    return out.to_numpy(dtype=np.float64)


def _ewm(x: np.ndarray, *, span: float | None = None, alpha: float | None = None) -> np.ndarray:
    f = _frame(x)
    e = f.ewm(span=span, adjust=False) if span is not None else f.ewm(alpha=alpha, adjust=False)
    return e.mean().to_numpy(dtype=np.float64)


def _shift(x: np.ndarray, k: int = 1, fill: float = np.nan) -> np.ndarray:
    out = np.full_like(np.asarray(x, dtype=np.float64), fill)
    if k == 0:
        return np.asarray(x, dtype=np.float64).copy()
    if k > 0:
        out[k:] = x[:-k]
    else:
        out[:k] = x[-k:]
    return out


def _atr(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    pc = _shift(c, 1)
    tr = np.nanmax(np.vstack([h - lo, np.abs(h - pc), np.abs(lo - pc)]), axis=0)
    tr[0] = h[0] - lo[0]
    return _ewm(tr, alpha=1.0 / n)


def _rsi(c: np.ndarray, n: int = 14) -> np.ndarray:
    d = np.diff(c, prepend=c[0])
    up = _ewm(np.where(d > 0, d, 0.0), alpha=1.0 / n)
    dn = _ewm(np.where(d < 0, -d, 0.0), alpha=1.0 / n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(dn > 0, up / dn, np.inf)
    return 100.0 - 100.0 / (1.0 + rs)


def _adx(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(lo, prepend=lo[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atr = _atr(h, lo, c, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100.0 * _ewm(pdm, alpha=1.0 / n) / atr
        mdi = 100.0 * _ewm(mdm, alpha=1.0 / n) / atr
        dx = 100.0 * np.abs(pdi - mdi) / (pdi + mdi)
    dx = np.where(np.isfinite(dx), dx, 0.0)
    return _ewm(dx, alpha=1.0 / n)


def _supertrend_dir(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int = 22, mult: float = 3.0) -> tuple[np.ndarray, np.ndarray]:
    atr = _atr(h, lo, c, n)
    mid = 0.5 * (h + lo)
    ub = mid + mult * atr
    lb = mid - mult * atr
    m = c.shape[0]
    fub = np.empty(m)
    flb = np.empty(m)
    direction = np.ones(m)
    line = np.empty(m)
    fub[0], flb[0] = ub[0], lb[0]
    line[0] = lb[0]
    for i in range(1, m):
        fub[i] = ub[i] if (ub[i] < fub[i - 1] or c[i - 1] > fub[i - 1]) else fub[i - 1]
        flb[i] = lb[i] if (lb[i] > flb[i - 1] or c[i - 1] < flb[i - 1]) else flb[i - 1]
        if direction[i - 1] > 0:
            direction[i] = -1.0 if c[i] < flb[i] else 1.0
        else:
            direction[i] = 1.0 if c[i] > fub[i] else -1.0
        line[i] = flb[i] if direction[i] > 0 else fub[i]
    return direction, line


def _ewma_sigma_forecast(r: np.ndarray, lam: float = 0.94, warm: int = 20) -> np.ndarray:
    """sigma_{t|t-1}: EWMA vol using returns through t-1 only (NaN-safe)."""
    x = np.where(np.isfinite(r), r, 0.0)
    m = x.shape[0]
    out = np.full(m, np.nan)
    if m == 0:
        return out
    init = float(np.mean(x[:warm] ** 2)) if m >= 2 else float(x[0] ** 2)
    var = max(init, 1e-12)
    for t in range(m):
        out[t] = math.sqrt(var)
        var = lam * var + (1.0 - lam) * x[t] * x[t]
    return out


_BOCPD_RMAX = 200
_BOCPD_HAZARD = 1.0 / 200.0
_BOCPD_SHORT = 10
_BOCPD_K = np.arange(_BOCPD_RMAX + 1, dtype=np.float64)
_BOCPD_ALPHA = 1.0 + 0.5 * _BOCPD_K
_BOCPD_KAPPA = 1.0 + _BOCPD_K
_BOCPD_LGC = np.array([math.lgamma(a + 0.5) - math.lgamma(a) for a in _BOCPD_ALPHA])


def bocpd_recent_changepoint_prob(z: np.ndarray, hazard: float = _BOCPD_HAZARD) -> np.ndarray:
    """Adams-MacKay online BOCPD on standardised returns: P(run length < 10 | z_1..z_t).

    Normal-Gamma prior (mu0 0, kappa0 1, alpha0 1, beta0 1), constant hazard, Student-t predictive,
    run length truncated at 200 with the tail folded into the last bucket. Strictly causal recursion.
    """
    m = z.shape[0]
    out = np.zeros(m)
    run = np.array([1.0])
    mu = np.array([0.0])
    beta = np.array([1.0])
    last = 0.0
    for t in range(m):
        x = z[t]
        if not math.isfinite(x):
            out[t] = last
            continue
        x = _clamp_f(float(x), -8.0, 8.0)
        k = run.shape[0]
        alpha = _BOCPD_ALPHA[:k]
        kappa = _BOCPD_KAPPA[:k]
        dof = 2.0 * alpha
        scale2 = beta * (kappa + 1.0) / (alpha * kappa)
        logp = _BOCPD_LGC[:k] - 0.5 * np.log(np.pi * dof * scale2) - (alpha + 0.5) * np.log1p((x - mu) ** 2 / (scale2 * dof))
        pred = np.exp(logp)
        growth = run * pred * (1.0 - hazard)
        cp = float(np.sum(run * pred * hazard))
        new = np.empty(k + 1)
        new[0] = cp
        new[1:] = growth
        mu_new = np.empty(k + 1)
        beta_new = np.empty(k + 1)
        mu_new[0], beta_new[0] = 0.0, 1.0
        mu_new[1:] = (kappa * mu + x) / (kappa + 1.0)
        beta_new[1:] = beta + kappa * (x - mu) ** 2 / (2.0 * (kappa + 1.0))
        if new.shape[0] > _BOCPD_RMAX + 1:
            tail = float(new[_BOCPD_RMAX:].sum())
            new = new[: _BOCPD_RMAX + 1]
            new[_BOCPD_RMAX] = tail
            mu_new = mu_new[: _BOCPD_RMAX + 1]
            beta_new = beta_new[: _BOCPD_RMAX + 1]
        s = float(new.sum())
        if not math.isfinite(s) or s <= 0.0:
            run, mu, beta = np.array([1.0]), np.array([0.0]), np.array([1.0])
            out[t] = 1.0
            last = 1.0
            continue
        run = new / s
        mu, beta = mu_new, beta_new
        last = float(run[:_BOCPD_SHORT].sum())
        out[t] = last
    return out


def conformal_scale(z: np.ndarray, window: int = 500, minp: int = 50) -> np.ndarray:
    """clamp(1.645 / q90(|z|) over the trailing window, 0.15, 1.0); 1.0 before minp observations."""
    q = _roll(np.abs(z), window, "quantile", minp=minp, q=0.90)
    with np.errstate(divide="ignore", invalid="ignore"):
        s = np.where(np.isfinite(q) & (q > 0), 1.645 / q, 1.0)
    return np.clip(s, float(SIZE_MULT_FLOOR), float(SIZE_MULT_CAP))


def bocpd_conformal_multiplier(r: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Combined size multiplier from a return stream (decided at t from returns through t)."""
    sig = _ewma_sigma_forecast(r)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(np.isfinite(r) & (sig > 0), r / sig, np.nan)
    cp = bocpd_recent_changepoint_prob(z)
    conf = conformal_scale(np.where(np.isfinite(z), z, 0.0))
    mult = np.clip((1.0 - float(BOCPD_SHOCK_ATTENUATION) * cp) * conf, float(SIZE_MULT_FLOOR), float(SIZE_MULT_CAP))
    return mult, cp


def daily_regime_multiplier(close: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-day multiplier known at that day's close: MA200 trend and 10d/180d vol-spike stress proxy."""
    ma = _roll(close, 200, "mean")
    below = np.isfinite(ma) & (close < ma)
    lr = np.log(close / _shift(close, 1))
    v10 = _roll(lr, 10, "std")
    v180 = _roll(lr, 180, "std", minp=120)
    with np.errstate(divide="ignore", invalid="ignore"):
        stress = np.isfinite(v10) & np.isfinite(v180) & (v180 > 0) & (v10 / v180 > 1.5)
    mult = np.full(close.shape[0], float(REGIME_NORMAL_MULT))
    mult[below ^ stress] = float(REGIME_STRESS_MULT)
    mult[below & stress] = float(REGIME_CRISIS_MULT)
    return mult, below, stress


def _lookup_daily(src_dates: np.ndarray, src_vals: np.ndarray, query_dates: np.ndarray, lag_days: int,
                  default: float = 1.0) -> tuple[np.ndarray, int]:
    """Value of the source at (query date - lag); default where the source has no such day."""
    q = query_dates.astype("datetime64[D]") - np.timedelta64(lag_days, "D")
    pos = np.searchsorted(src_dates, q, side="left")
    ok = (pos < src_dates.shape[0])
    pos_c = np.minimum(pos, src_dates.shape[0] - 1)
    ok &= src_dates[pos_c] == q
    out = np.where(ok, src_vals[pos_c], default)
    return out.astype(np.float64), int((~ok).sum())


def _phi(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF (Abramowitz-Stegun 7.1.26, |err| < 1.5e-7), vectorised."""
    s = np.sign(x)
    a = np.abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + 0.3275911 * a)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * np.exp(-a * a)
    return 0.5 * (1.0 + s * y)


def vpin_toxicity(bars: BarSeries, window: int = 50, pct_window: int = 2000) -> tuple[np.ndarray, np.ndarray, str]:
    """VPIN from taker-buy volume (or bulk volume classification) and a causal 90th-percentile toxic flag."""
    qv = bars.qvol
    if bars.tbq is not None:
        tb = bars.tbq
        method = "TAKER_BUY_VOLUME"
    else:
        lr = np.log(bars.close / _shift(bars.close, 1))
        sd = _roll(lr, 100, "std", minp=20)
        with np.errstate(divide="ignore", invalid="ignore"):
            zz = np.where(np.isfinite(lr) & (sd > 0), lr / sd, 0.0)
        tb = qv * _phi(zz)
        method = "BULK_VOLUME_CLASSIFICATION"
    imb = np.abs(2.0 * tb - qv)
    num = _roll(imb, window, "sum", minp=window)
    den = _roll(qv, window, "sum", minp=window)
    with np.errstate(divide="ignore", invalid="ignore"):
        vpin = np.where(den > 0, num / den, np.nan)
    thr = _roll(vpin, pct_window, "quantile", minp=200, q=0.90)
    toxic = np.isfinite(vpin) & np.isfinite(thr) & (vpin > thr)
    return vpin, toxic, method


def cascade_flag(r: np.ndarray, k: float = 5.0, cool: int = 4) -> np.ndarray:
    """|r_t| > k * sigma_{t|t-1}, held for ``cool`` further bars (strictly causal)."""
    sig = _ewma_sigma_forecast(r)
    jump = (np.isfinite(r) & (sig > 0) & (np.abs(r) > k * sig)).astype(np.float64)
    held = _roll(jump, cool + 1, "max", minp=1)
    return held > 0


@dataclass(frozen=True)
class BarOverlays:
    """Every upgrade overlay for one bar series, decided at bar close from data through that bar."""

    atr: np.ndarray
    regime: np.ndarray  # daily regime of (bar day - 1)
    sizing: np.ndarray  # BOCPD x conformal from completed hours
    cp_prob: np.ndarray
    toxic: np.ndarray
    cascade: np.ndarray
    vpin_method: str
    regime_missing_days: int
    vpin: np.ndarray


def _hourly_map(bars: BarSeries, values_fn: Callable[[np.ndarray], tuple[np.ndarray, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    """Aggregate closes into completed hours, run a causal function on hourly log returns, map back."""
    hour = bars.t_ms // HOUR_MS
    last_in_hour = np.r_[hour[1:] != hour[:-1], True]
    h_close = bars.close[last_in_hour]
    h_end = (hour[last_in_hour] + 1) * HOUR_MS
    h_lr = np.log(h_close / _shift(h_close, 1))
    a, b = values_fn(h_lr)
    bar_close = bars.t_ms + bars.bar_ms
    pos = np.searchsorted(h_end, bar_close, side="right") - 1
    ok = pos >= 0
    pos_c = np.maximum(pos, 0)
    return np.where(ok, a[pos_c], 1.0), np.where(ok, b[pos_c], 0.0)


def bar_overlays(bars: BarSeries, regime_dates: np.ndarray, regime_mult: np.ndarray) -> BarOverlays:
    atr = _atr(bars.high, bars.low, bars.close, 14)
    days = (bars.t_ms // SECONDS_DAY_MS).astype("datetime64[D]")
    reg, missing = _lookup_daily(regime_dates, regime_mult, days, lag_days=1)
    sizing, cp = _hourly_map(bars, bocpd_conformal_multiplier)
    vpin, toxic, method = vpin_toxicity(bars)
    lr = np.log(bars.close / _shift(bars.close, 1))
    casc = cascade_flag(lr)
    return BarOverlays(atr, reg, sizing, cp, toxic, casc, method, missing, np.where(np.isfinite(vpin), vpin, -1.0))


# ---------------------------------------------------------------------------
# Exact Decimal cost ledger
# ---------------------------------------------------------------------------


class CostLedger:
    """Exact per-day cost ledger (Decimal). Amounts are fractions of book capital."""

    __slots__ = ("by_day", "total", "fills")

    def __init__(self, n_days: int) -> None:
        self.by_day: list[Decimal] = [Decimal(0)] * n_days
        self.total = Decimal(0)
        self.fills = 0

    def charge(self, day: int, notional: float, bp: Decimal) -> None:
        if not math.isfinite(notional):
            raise ResurrectionLabError("NON_FINITE", "non-finite notional in cost ledger")
        if notional == 0.0:
            return
        with localcontext(_CTX):
            amt = Decimal(repr(round(abs(float(notional)), 12))) * bp / Decimal(10_000)
            self.by_day[day] += amt
            self.total += amt
        self.fills += 1

    def as_float(self) -> np.ndarray:
        return np.array([float(x) for x in self.by_day], dtype=np.float64)


# ---------------------------------------------------------------------------
# Engine output + metrics
# ---------------------------------------------------------------------------


@dataclass
class EngineRun:
    dates: np.ndarray  # datetime64[D]
    net: np.ndarray  # daily net return (fraction of capital)
    cost: np.ndarray  # daily cost (float view of the ledger)
    cost_total: Decimal
    turnover: np.ndarray  # daily notional traded / capital
    trade_pnls: np.ndarray  # per-trade (or per-window / per-day) P&L for win rate and profit factor
    trade_count: int
    ppy: int
    win_basis: str
    decision_path: np.ndarray | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _split_points(n: int) -> tuple[int, int]:
    is_end = int(math.floor(n * IS_FRACTION))
    purge = max(MIN_PURGE_DAYS, int(math.ceil(n * PURGE_FRACTION)))
    return is_end, min(n, is_end + purge)


def _sharpe(x: np.ndarray, ppy: int) -> float:
    if x.shape[0] < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0
    return float(np.mean(x)) / sd * math.sqrt(ppy)


def _sortino(x: np.ndarray, ppy: int) -> float:
    if x.shape[0] < 2:
        return 0.0
    down = np.minimum(x, 0.0)
    dd = math.sqrt(float(np.mean(down * down)))
    if dd <= 1e-15:
        return 0.0
    return float(np.mean(x)) / dd * math.sqrt(ppy)


def _drawdown(x: np.ndarray) -> tuple[float, int, int, np.ndarray]:
    eq = np.cumprod(1.0 + x)
    if eq.shape[0] == 0:
        return 0.0, 0, 0, eq
    if np.any(eq <= 0):
        first = int(np.argmax(eq <= 0))
        return 100.0, 0, first, np.maximum(eq, 0.0)
    peak = np.maximum.accumulate(np.r_[1.0, eq])[1:]
    dd = 1.0 - eq / peak
    trough = int(np.argmax(dd))
    pk = int(np.argmax(eq[: trough + 1])) if trough > 0 else 0
    return float(dd[trough]) * 100.0, pk, trough, eq


def compute_metrics(run: EngineRun) -> dict[str, Any]:
    """Full / IS / OOS metrics of a daily net series. Every value is an exact Decimal string or an int."""
    net = np.asarray(run.net, dtype=np.float64)
    n = int(net.shape[0])
    if n < 20:
        raise ResurrectionLabError("EMPTY_SERIES", f"need at least 20 daily observations, got {n}")
    for name, arr in (("net", net), ("cost", run.cost), ("turnover", run.turnover), ("trade_pnls", run.trade_pnls)):
        if not np.all(np.isfinite(arr)):
            raise ResurrectionLabError("NON_FINITE_RETURNS", f"{name} contains NaN or Inf")
    is_end, oos_start = _split_points(n)
    is_seg, oos_seg = net[:is_end], net[oos_start:]
    dd, _, _, _ = _drawdown(net)
    ann = float(np.mean(net)) * run.ppy * 100.0
    tp = run.trade_pnls[run.trade_pnls != 0.0]
    wins = float(tp[tp > 0].sum())
    losses = float(-tp[tp < 0].sum())
    pf = (wins / losses) if losses > 0 else (999.9999 if wins > 0 else 0.0)
    with localcontext(_CTX):
        cost_drag = run.cost_total / Decimal(n) * Decimal(run.ppy) * Decimal(10_000)
    return {
        "sharpe_full": _qs(_sharpe(net, run.ppy)),
        "sharpe_is": _qs(_sharpe(is_seg, run.ppy)),
        "sharpe_oos": _qs(_sharpe(oos_seg, run.ppy)),
        "sortino_oos": _qs(_sortino(oos_seg, run.ppy)),
        "ann_return_pct": _qs(ann),
        "max_dd_pct": _qs(dd),
        "calmar": _qs(ann / dd if dd > 1e-12 else 0.0),
        "win_rate_pct": _qs(100.0 * float((tp > 0).mean()) if tp.shape[0] else 0.0),
        "win_rate_basis": run.win_basis,
        "profit_factor": _qs(min(pf, 999.9999)),
        "trade_count": int(run.trade_count),
        "turnover_ann": _qs(float(np.mean(run.turnover)) * run.ppy),
        "cost_drag_bps_yr": _qs(cost_drag),
        "n_days": n,
        "is_days": is_end,
        "purge_days": oos_start - is_end,
        "oos_days": n - oos_start,
        "start_utc": _iso_day(run.dates[0]),
        "end_utc": _iso_day(run.dates[-1]),
        "oos_start_utc": _iso_day(run.dates[min(oos_start, n - 1)]),
    }


def compute_dsr(net: np.ndarray, n_trials: int, ppy: int) -> dict[str, str]:
    res = compute_psr_dsr([float(x) for x in net], n_trials=n_trials, firm_sr_sd=DEFAULT_FIRM_SR_SD, periods_per_year=ppy)
    return {
        "psr": _qs(res["psr"], 6),
        "dsr": _qs(res["dsr"], 6),
        "expected_max_sharpe_ann": _qs(res["expected_max_sharpe_ann"], 4),
    }


def pbo_cscv_rank_logit(perf: np.ndarray, n_splits: int) -> dict[str, float]:
    """CSCV PBO (Bailey, Borwein, Lopez de Prado, Zhu 2015): P(logit of the IS winner's OOS rank <= 0).

    Same rank-logit rule as ``apex.validation.overfit.pbo_cscv``; the metric is per-block mean / sd.
    """
    t_len, n_cfg = perf.shape
    s = n_splits - n_splits % 2
    blocks = np.array_split(np.arange(t_len), s)

    def _metric(x: np.ndarray) -> np.ndarray:
        sd = x.std(axis=0, ddof=1)
        return x.mean(axis=0) / (sd + 1e-12)

    lambdas: list[float] = []
    oos_loss = 0
    for combo in itertools.combinations(range(s), s // 2):
        is_idx = np.concatenate([blocks[k] for k in combo])
        oos_idx = np.concatenate([blocks[k] for k in range(s) if k not in combo])
        is_m, oos_m = _metric(perf[is_idx]), _metric(perf[oos_idx])
        best = int(np.argmax(is_m))
        rank = float((oos_m < oos_m[best]).sum()) + 0.5 * (float((oos_m == oos_m[best]).sum()) - 1.0)
        w = (rank + 1.0) / (n_cfg + 1.0)
        lambdas.append(math.log(w / (1.0 - w)))
        oos_loss += int(oos_m[best] < 0)
    lam = np.array(lambdas)
    return {"pbo": float((lam <= 0).mean()), "lambda_median": float(np.median(lam)),
            "n_combinations": int(lam.shape[0]), "p_oos_loss": oos_loss / max(1, lam.shape[0])}


def compute_pbo(nets: Sequence[np.ndarray], ppy: int) -> dict[str, Any]:
    perf = np.column_stack([np.asarray(x, dtype=np.float64) for x in nets])
    t_len = perf.shape[0]
    blocks = PBO_BLOCKS if t_len >= PBO_BLOCKS * 4 else max(2, (t_len // 4) // 2 * 2)
    res = pbo_cscv_rank_logit(perf, blocks)
    is_end, _ = _split_points(t_len)
    is_sharpes = [_sharpe(perf[:is_end, j], ppy) for j in range(perf.shape[1])]
    best = int(np.argmax(is_sharpes))
    return {
        "pbo": _qs(res["pbo"], 4),
        "n_configs": int(perf.shape[1]),
        "n_blocks": int(blocks),
        "n_combinations": int(res["n_combinations"]),
        "lambda_median": _qs(res["lambda_median"] if math.isfinite(res["lambda_median"]) else 0.0, 4),
        "p_oos_loss": _qs(res["p_oos_loss"], 4),
        "config_ids": list(CONFIG_IDS),
        "is_best_config": CONFIG_IDS[best],
    }


def equity_curve_summary(run: EngineRun, points: int = 12) -> dict[str, Any]:
    dd, pk, tr, eq = _drawdown(run.net)
    n = eq.shape[0]
    idx = sorted(set(int(round(i)) for i in np.linspace(0, n - 1, min(points, n))))
    return {
        "final_equity_multiple": _qs(eq[-1], 6),
        "peak_equity_multiple": _qs(float(np.max(eq)), 6),
        "max_dd_pct": _qs(dd),
        "max_dd_peak_utc": _iso_day(run.dates[pk]),
        "max_dd_trough_utc": _iso_day(run.dates[tr]),
        "points": [{"date_utc": _iso_day(run.dates[i]), "equity_multiple": _qs(eq[i], 6)} for i in idx],
    }


# ---------------------------------------------------------------------------
# Daily cross-sectional books (HL_EDGE 142, 143, 146, 147, 148, 150, 151)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BookInputs:
    strategy_id: str
    dates: np.ndarray
    symbols: tuple[str, ...]
    close: np.ndarray
    ret: np.ndarray  # simple return t-1 -> t
    logret: np.ndarray
    qvol: np.ndarray
    funding_sig: np.ndarray  # funding the signal reads
    funding_pnl: np.ndarray  # funding the book pays (long pays positive)
    spot: np.ndarray | None
    hl_funding: np.ndarray | None
    eval_start: int
    eval_end: int
    btc_col: int
    eth_col: int
    regime: np.ndarray  # per-day multiplier known at that day's close
    market_ret: np.ndarray
    ppy: int
    large_tier: np.ndarray  # T x N: top-10 trailing volume (2 bp slippage tier)
    origin: str
    regime_origin: str
    regime_missing_days: int
    universe_label: str


def _index_of(dates: np.ndarray, day: str, side: str) -> int:
    return int(np.searchsorted(dates, np.datetime64(day, "D"), side=side))


def _topn_mask(liq: np.ndarray, valid: np.ndarray, top_n: int, floor: float) -> np.ndarray:
    lv = np.where(valid & np.isfinite(liq) & (liq >= floor), liq, -np.inf)
    order = np.argsort(-lv, axis=1, kind="stable")
    ranks = np.empty_like(order)
    rows = np.arange(lv.shape[0])[:, None]
    ranks[rows, order] = np.arange(lv.shape[1])[None, :]
    return (ranks < top_n) & np.isfinite(lv)


def _xs_z(x: np.ndarray, mask: np.ndarray) -> np.ndarray:
    v = np.where(mask & np.isfinite(x), x, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        cnt = np.sum(np.isfinite(v), axis=1, keepdims=True)
        mu = np.where(cnt > 0, np.nansum(v, axis=1, keepdims=True) / np.maximum(cnt, 1), np.nan)
        var = np.where(cnt > 1, np.nansum((v - mu) ** 2, axis=1, keepdims=True) / np.maximum(cnt - 1, 1), np.nan)
        z = (v - mu) / np.sqrt(var)
    return np.where(np.isfinite(z), z, np.nan)


def _thirds_weights(score: np.ndarray, elig: np.ndarray, invvol: np.ndarray, max_coin: float = 0.05,
                    min_names: int = 12, leg_gross: float = 0.5) -> np.ndarray:
    """Long the top third / short the bottom third of ``score``, inverse-vol, capped, dollar-neutral."""
    t_len, n = score.shape
    w = np.zeros((t_len, n))
    for t in range(t_len):
        m = elig[t] & np.isfinite(score[t]) & np.isfinite(invvol[t]) & (invvol[t] > 0)
        idx = np.flatnonzero(m)
        k = idx.size
        if k < min_names:
            continue
        n3 = k // 3
        order = np.argsort(score[t, idx], kind="stable")
        lo, hi = idx[order[:n3]], idx[order[-n3:]]
        row = np.zeros(n)
        row[hi] = leg_gross * invvol[t, hi] / invvol[t, hi].sum()
        row[lo] = -leg_gross * invvol[t, lo] / invvol[t, lo].sum()
        row = np.clip(row, -max_coin, max_coin)
        pos, neg = row[row > 0].sum(), -row[row < 0].sum()
        if pos > 0 and neg > 0:
            if pos > neg:
                row[row > 0] *= neg / pos
            else:
                row[row < 0] *= pos / neg
        w[t] = row
    return w


def _glide(w: np.ndarray, k: int) -> np.ndarray:
    """k-tranche glide: mean of the last k daily targets (missing history counts as flat)."""
    if k <= 1:
        return w.copy()
    c = np.cumsum(np.vstack([np.zeros((1, w.shape[1])), w]), axis=0)
    out = np.empty_like(w)
    t_len = w.shape[0]
    head = min(k - 1, t_len)
    out[:head] = c[1:head + 1] / k
    if t_len >= k:
        out[k - 1:] = (c[k:] - c[:-k]) / k
    return out


def _rolling_beta(y: np.ndarray, x: np.ndarray, w: int, minp: int) -> np.ndarray:
    valid = np.isfinite(y) & np.isfinite(x)[:, None]
    xx = np.where(valid, x[:, None], np.nan)
    yy = np.where(valid, y, np.nan)
    exy = _roll(xx * yy, w, "mean", minp)
    ex = _roll(xx, w, "mean", minp)
    ey = _roll(yy, w, "mean", minp)
    exx = _roll(xx * xx, w, "mean", minp)
    with np.errstate(invalid="ignore", divide="ignore"):
        b = (exy - ex * ey) / (exx - ex * ex)
    return np.where(np.isfinite(b), b, np.nan)


def _shadow_returns(w: np.ndarray, inp: BookInputs) -> np.ndarray:
    prev = np.vstack([np.zeros((1, w.shape[1])), w[:-1]])
    r = np.where(np.isfinite(inp.ret), inp.ret, 0.0)
    f = np.where(np.isfinite(inp.funding_pnl), inp.funding_pnl, 0.0)
    return (prev * r).sum(axis=1) - (prev * f).sum(axis=1)


def prepare_crypto_book(panel: DailyPanel, btc: DailySeries, spec: ArchivedSpec, real_windows: bool,
                        hl_pnl_funding: bool) -> BookInputs:
    t_all = panel.dates.shape[0]
    if real_windows and spec.dev_window is not None:
        e0 = _index_of(panel.dates, spec.dev_window[0], "left")
        e1 = _index_of(panel.dates, spec.dev_window[1], "right")
    else:
        e0, e1 = min(90, t_all // 5), t_all
    if e1 - e0 < 60:
        raise ResurrectionLabError("INSUFFICIENT_DATA", f"{spec.strategy_id}: only {e1 - e0} days in its window")
    # Only columns that are never listed before e1 are dropped (all-NaN columns cannot change any output).
    # A liquidity pre-filter over the window would leak future liquidity into early universes, so none is used.
    cols = np.flatnonzero(np.isfinite(panel.close[:e1]).any(axis=0)).astype(np.int64)
    symbols = tuple(panel.symbols[j] for j in cols)
    if "BTCUSDT" not in symbols or "ETHUSDT" not in symbols:
        raise ResurrectionLabError("INSUFFICIENT_DATA", "BTCUSDT and ETHUSDT are required in the crypto panel")
    close = panel.close[:e1][:, cols]
    prev = _shift(close, 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        ret = close / prev - 1.0
        logret = np.log(close / prev)
    fund = panel.funding[:e1][:, cols]
    hl = panel.hl_funding[:e1][:, cols] if panel.hl_funding is not None else None
    fpnl = np.where(np.isfinite(hl), hl, fund) if (hl_pnl_funding and hl is not None) else fund
    fpnl = np.where(np.isfinite(close), fpnl, 0.0)
    mult, _, _ = daily_regime_multiplier(btc.close)
    regime, missing = _lookup_daily(btc.dates, mult, panel.dates[:e1], lag_days=0)
    qv = panel.qvol[:e1][:, cols]
    liq_mean = _roll(qv, 30, "mean", 20)
    large = _topn_mask(liq_mean, np.isfinite(close), 10, 0.0)
    btc_col, eth_col = symbols.index("BTCUSDT"), symbols.index("ETHUSDT")
    origin = panel.origin if panel.origin == btc.origin else DATA_ORIGIN_MIXED
    return BookInputs(
        spec.strategy_id, panel.dates[:e1], symbols, close, ret, logret, qv, fund, fpnl,
        panel.spot[:e1][:, cols] if panel.spot is not None else None, hl, e0, e1, btc_col, eth_col,
        regime, ret[:, btc_col], 365, large, origin, btc.origin, missing,
        f"{len(symbols)} Binance USD-M perps listed at some point before the window end (delisted included)",
    )


def prepare_stock_book(panel: StockPanel, spec: ArchivedSpec, real_windows: bool) -> BookInputs:
    t_all = panel.dates.shape[0]
    if real_windows and spec.dev_window is not None:
        e0 = _index_of(panel.dates, spec.dev_window[0], "left")
        e1 = _index_of(panel.dates, spec.dev_window[1], "right")
    else:
        e0, e1 = min(60, t_all // 5), t_all
    close = panel.close[:e1]
    prev = _shift(close, 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        ret = close / prev - 1.0
        logret = np.log(close / prev)
    daily_rate = float(XYZ_FUNDING_ANN) / 252.0
    fpnl = np.where(np.isfinite(close), daily_rate, 0.0)
    fin = np.isfinite(ret)
    cnt = fin.sum(axis=1)
    ew = np.where(cnt > 0, np.where(fin, ret, 0.0).sum(axis=1) / np.maximum(cnt, 1), 0.0)
    index_level = np.cumprod(1.0 + ew)
    regime, _, _ = daily_regime_multiplier(index_level)
    n = close.shape[1]
    return BookInputs(
        spec.strategy_id, panel.dates[:e1], panel.symbols, close, ret, logret, panel.usd[:e1],
        np.zeros_like(close), fpnl, None, None, e0, e1, 0, min(1, n - 1), regime, ew, 252,
        np.zeros_like(close, dtype=bool), panel.origin, panel.origin, 0,
        f"{n} US single stocks (xyz perp proxy); equal-weight index for regime",
    )


def _finalize_book_weights(w_struct: np.ndarray, inp: BookInputs, cfg: UpgradeConfig, band: float) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply the causal upgrade overlays, the no-trade band and the cascade veto (reductions always pass)."""
    t_len, n = w_struct.shape
    mult = np.ones(t_len)
    diag: dict[str, Any] = {}
    shadow = _shadow_returns(w_struct, inp)
    if cfg.regime:
        mult *= inp.regime
        diag["regime_mean_mult"] = _qs(float(np.mean(inp.regime[inp.eval_start:])), 4)
    if cfg.bocpd:
        bm, _ = bocpd_conformal_multiplier(shadow)
        mult *= bm
        diag["bocpd_conformal_mean_mult"] = _qs(float(np.mean(bm[inp.eval_start:])), 4)
    target = w_struct * mult[:, None]
    stop_mask = np.zeros((t_len, n), dtype=bool)
    if cfg.stop:
        atrp = _ewm(np.abs(inp.logret), alpha=1.0 / 14.0)
        prev_sign = np.sign(np.vstack([np.zeros((1, n)), w_struct[:-1]]))
        with np.errstate(invalid="ignore"):
            adverse = (prev_sign * np.where(np.isfinite(inp.logret), inp.logret, 0.0) < 0) & (
                np.abs(np.where(np.isfinite(inp.logret), inp.logret, 0.0)) > 4.0 * _shift(atrp, 1, 1.0))
        stop_mask = _roll(adverse.astype(np.float64), 7, "max", 1) > 0
        diag["vol_stop_coin_days"] = int(stop_mask[inp.eval_start:].sum())
    veto = np.zeros(t_len, dtype=bool)
    if cfg.toxicity:
        m_sig = _ewma_sigma_forecast(inp.market_ret)
        s_sig = _ewma_sigma_forecast(shadow)
        veto = ((np.abs(inp.market_ret) > 4.0 * m_sig) & np.isfinite(inp.market_ret)) | (shadow < -4.0 * s_sig)
        diag["cascade_veto_days"] = int(veto[inp.eval_start:].sum())
    listed = np.isfinite(inp.close)
    out = np.zeros_like(target)
    prev = np.zeros(n)
    for t in range(t_len):
        tgt = np.where(listed[t], target[t], 0.0)
        if cfg.stop:
            tgt = np.where(stop_mask[t], 0.0, tgt)
        if veto[t]:
            same = np.sign(tgt) == np.sign(prev)
            tgt = np.where(same & (np.abs(tgt) > np.abs(prev)), prev, np.where(same, tgt, 0.0))
        if band > 0.0:
            keep = (np.abs(tgt - prev) < band) & listed[t]
            if cfg.stop:
                keep &= ~stop_mask[t]
            tgt = np.where(keep, prev, tgt)
        out[t] = tgt
        prev = tgt
    return out, diag


def _simulate_book(w: np.ndarray, inp: BookInputs, large_bp: Decimal, small_bp: Decimal) -> EngineRun:
    e0, e1 = inp.eval_start, inp.eval_end
    w = np.where(np.isfinite(inp.close), w, 0.0)
    w[:e0] = 0.0
    prev = np.vstack([np.zeros((1, w.shape[1])), w[:-1]])
    r = np.where(np.isfinite(inp.ret), inp.ret, 0.0)
    f = np.where(np.isfinite(inp.funding_pnl), inp.funding_pnl, 0.0)
    gross = (prev * r).sum(axis=1)
    fund = (prev * f).sum(axis=1)
    prev_close = _shift(inp.close, 1)
    delisted = (prev != 0.0) & ~np.isfinite(inp.close) & np.isfinite(prev_close)
    dw = np.abs(w - prev)
    turnover = dw.sum(axis=1)
    m = e1 - e0
    ledger = CostLedger(m)
    for k, t in enumerate(range(e0, e1)):
        large = float(dw[t][inp.large_tier[t]].sum())
        ledger.charge(k, large, large_bp)
        ledger.charge(k, float(turnover[t]) - large, small_bp)
        if delisted[t].any():
            ledger.charge(k, float(np.abs(prev[t][delisted[t]]).sum()), DELIST_PENALTY_BP)
    cost = ledger.as_float()
    net = gross[e0:e1] - fund[e0:e1] - cost
    trades = int((dw[e0:e1] > 1e-10).sum())
    return EngineRun(inp.dates[e0:e1], net, cost, ledger.total, turnover[e0:e1], net.copy(), trades, inp.ppy, "daily_net")


# ----------------------------- book builders (depend only on the structural flag) ---------------------------


def _iv(logret: np.ndarray, w: int = 30) -> np.ndarray:
    sd = _roll(logret, w, "std", 10)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(np.isfinite(sd) & (sd > 0), 1.0 / sd, np.nan)


def _hist_ok(inp: BookInputs, days: int = 10) -> np.ndarray:
    return _roll(np.isfinite(inp.ret).astype(np.float64), 30, "sum", 1) >= days


def _book_funding_persistence(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    f = inp.funding_sig
    if structural and inp.hl_funding is not None:
        f = np.where(np.isfinite(inp.hl_funding), 0.5 * (f + inp.hl_funding), f)
    mu = _roll(f, 7, "mean", 5)
    sd = _roll(f, 7, "std", 5) + 5e-5
    cons = np.abs(_roll(np.sign(f), 7, "mean", 5))
    fir = mu / sd * cons
    liq = _roll(inp.qvol, 30, "mean", 20)
    elig = _topn_mask(liq, np.isfinite(inp.close) & _hist_ok(inp), 50, 5e5)
    w = _thirds_weights(-fir, elig, _iv(inp.logret))
    beta = _rolling_beta(inp.logret, inp.logret[:, inp.btc_col], 30, 20)
    b_port = np.nansum(w * np.where(np.isfinite(beta), beta, 1.0), axis=1)
    w[:, inp.btc_col] += np.clip(-b_port, -0.25, 0.25)
    return _glide(w, 14 if structural else 7), (0.0025 if structural else 0.0)


def _book_orthogonal_factors(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    r = inp.logret
    fb, fe = r[:, inp.btc_col], r[:, inp.eth_col]
    valid = np.isfinite(r) & np.isfinite(fb)[:, None] & np.isfinite(fe)[:, None]
    x1 = np.where(valid, fb[:, None], np.nan)
    x2 = np.where(valid, fe[:, None], np.nan)
    y = np.where(valid, r, np.nan)
    ridge = 1e-6
    s11 = _roll(x1 * x1, 60, "sum", 40) + ridge
    s12 = _roll(x1 * x2, 60, "sum", 40)
    s22 = _roll(x2 * x2, 60, "sum", 40) + ridge
    s1y = _roll(x1 * y, 60, "sum", 40)
    s2y = _roll(x2 * y, 60, "sum", 40)
    with np.errstate(invalid="ignore", divide="ignore"):
        det = s11 * s22 - s12 * s12
        b1 = (s22 * s1y - s12 * s2y) / det
        b2 = (s11 * s2y - s12 * s1y) / det
    eps = r - (_shift(b1, 1) * fb[:, None] + _shift(b2, 1) * fe[:, None])
    e_mom = eps
    if structural:
        e_mom = eps / (_shift(_roll(eps, 30, "std", 20), 1) + 1e-6)
    rmom = _roll(e_mom, 28, "sum", 20) / (_roll(e_mom, 28, "std", 20) * math.sqrt(28.0) + 1e-6)
    ilv = -np.log(_roll(eps, 30, "std", 20) + 1e-6)
    liq = _roll(inp.qvol, 30, "mean", 20)
    valid_c = np.isfinite(inp.close) & _hist_ok(inp)
    valid_c[:, [inp.btc_col, inp.eth_col]] = False
    elig = _topn_mask(liq, valid_c, 50, 5e5)
    z = 0.5 * _xs_z(rmom, elig) + 0.5 * _xs_z(ilv, elig)
    w = _thirds_weights(z, elig, _iv(inp.logret))
    return _glide(w, 14 if structural else 7), (0.005 if structural else 0.0025)


def _book_spot_perp_basis(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    if inp.spot is None:
        raise ResurrectionLabError("INSUFFICIENT_DATA", "spot closes are required for spot_perp_basis")
    with np.errstate(invalid="ignore", divide="ignore"):
        basis = np.log(inp.close / inp.spot)
    scale_ok = np.abs(_roll(basis, 30, "median", 10)) < 0.05
    lb = 14 if structural else 7
    b_l = _roll(basis, lb, "mean", lb // 2 + 1)
    f_l = _roll(inp.funding_sig, lb, "mean", lb // 2 + 1)
    liq = _roll(inp.qvol, 30, "median", 20)
    elig = _topn_mask(liq, np.isfinite(inp.close) & scale_ok & np.isfinite(b_l) & np.isfinite(f_l) & _hist_ok(inp), 100, 5e5)
    score = np.full_like(b_l, np.nan)
    for t in range(b_l.shape[0]):
        idx = np.flatnonzero(elig[t])
        if idx.size < 12:
            continue
        xv, yv = f_l[t, idx], b_l[t, idx]
        vx = float(np.var(xv))
        if vx < 1e-16:
            resid = yv - yv.mean()
        else:
            beta = float(np.mean((xv - xv.mean()) * (yv - yv.mean()))) / vx
            resid = yv - (yv.mean() + beta * (xv - xv.mean()))
        score[t, idx] = -resid
    w = _thirds_weights(score, elig, _iv(inp.logret))
    return _glide(w, 14 if structural else 7), (0.0025 if structural else 0.0)


def _make_xyz_builder(panel: StockPanel) -> Callable[[BookInputs, bool], tuple[np.ndarray, float]]:
    def _builder(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
        e1 = inp.eval_end
        with np.errstate(invalid="ignore", divide="ignore"):
            r_id = np.log(panel.raw[:e1] / panel.open[:e1])
            r_tot = np.log(panel.close[:e1] / _shift(panel.close[:e1], 1))
        r_on = r_tot - r_id
        tug = _roll(r_id - r_on, 20, "sum", 20)
        liq = _roll(panel.usd[:e1], 30, "median", 20)
        elig = np.isfinite(liq) & (liq >= 5e7) & np.isfinite(tug) & np.isfinite(inp.close) & _hist_ok(inp, 20)
        w = _thirds_weights(tug, elig, _iv(r_tot))
        return _glide(w, 5), 0.0

    return _builder


def _ledoit_wolf(x: np.ndarray) -> np.ndarray:
    t_len, n = x.shape
    s = x.T @ x / t_len
    mu = float(np.trace(s)) / n
    f = mu * np.eye(n)
    d2 = float(np.sum((s - f) ** 2)) / n
    if d2 <= 0:
        return s
    x2 = np.sum(x * x, axis=1)
    b2_bar = (float(np.sum(x2 * x2)) - t_len * float(np.sum(s * s))) / (t_len * t_len) / n
    delta = min(max(b2_bar, 0.0), d2) / d2
    return delta * f + (1.0 - delta) * s


def _project_constraints(v: np.ndarray, max_coin: float, max_gross: float, beta: np.ndarray, max_beta: float) -> np.ndarray:
    w = v.copy()
    b = beta - beta.mean()
    bb = float(b @ b)
    for _ in range(4):
        w = w - w.mean()
        if bb > 0:
            ex = float(w @ beta)
            if abs(ex) > max_beta:
                w = w - (ex - math.copysign(max_beta, ex)) * b / bb
        w = np.clip(w, -max_coin, max_coin)
    g = float(np.abs(w).sum())
    if g > max_gross:
        w *= max_gross / g
    return w


def _qp_solve(alpha: np.ndarray, sigma: np.ndarray, w0: np.ndarray, c: np.ndarray, beta: np.ndarray,
              gamma: float = 12.0, lam: float = 2.5, iters: int = 60) -> np.ndarray:
    lip = gamma * max(float(np.abs(sigma).sum(axis=1).max()), 1e-12)
    step = 1.0 / lip
    w = _project_constraints(w0, 0.05, 1.0, beta, 0.10)
    yv = w.copy()
    tk = 1.0
    for _ in range(iters):
        v = yv - step * (-alpha + gamma * (sigma @ yv))
        d = v - w0
        v = w0 + np.sign(d) * np.maximum(np.abs(d) - step * lam * c, 0.0)
        w_new = _project_constraints(v, 0.05, 1.0, beta, 0.10)
        t_new = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * tk * tk))
        yv = w_new + ((tk - 1.0) / t_new) * (w_new - w)
        w, tk = w_new, t_new
    return w


def _book_l1_qp(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    f7 = _roll(inp.funding_sig, 7, "mean", 5)
    liq = _roll(inp.qvol, 30, "mean", 20)
    elig = _topn_mask(liq, np.isfinite(inp.close) & np.isfinite(f7) & _hist_ok(inp), 50, 5e5)
    beta60 = _rolling_beta(inp.logret, inp.logret[:, inp.btc_col], 60, 40)
    r = np.where(np.isfinite(inp.logret), inp.logret, 0.0)
    t_len, n = inp.close.shape
    w_all = np.zeros((t_len, n))
    prev = np.zeros(n)
    for t in range(t_len):
        idx = np.flatnonzero(elig[t])
        if idx.size < 12 or t < 60:
            prev = np.zeros(n)
            continue
        a = -(f7[t, idx] - float(np.mean(f7[t, idx])))
        x = r[max(0, t - 89):t + 1][:, idx]
        x = x - x.mean(axis=0)
        sigma = np.diag(np.maximum(np.var(x, axis=0), 1e-8)) if structural else _ledoit_wolf(x)
        c = np.where(inp.large_tier[t, idx], 6.5e-4, 10.5e-4)
        b = np.where(np.isfinite(beta60[t, idx]), beta60[t, idx], 1.0)
        sol = _qp_solve(a, sigma, prev[idx], c, b)
        row = np.zeros(n)
        row[idx] = sol
        w_all[t] = row
        prev = row
    return w_all, 0.0


def _book_funding_dispersion(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    f_obs = _shift(inp.funding_sig, 1)
    f7 = _roll(f_obs, 7, "mean", 7)
    liq = _roll(inp.qvol, 30, "median", 20)
    elig = _topn_mask(liq, np.isfinite(inp.close) & np.isfinite(f7) & _hist_ok(inp), 50, 5e5)
    base = _glide(_thirds_weights(-f7, elig, _iv(inp.logret)), 14 if structural else 7)
    if structural:
        return base, 0.0025
    t_len = f7.shape[0]
    y = np.zeros(t_len)
    for t in range(t_len):
        idx = np.flatnonzero(elig[t] & np.isfinite(f7[t]))
        if idx.size < 12:
            continue
        s = np.sort(f7[t, idx])
        n3 = idx.size // 3
        y[t] = 182.5 * max(0.0, float(s[-n3:].mean() - s[:n3].mean()))
    y_s = _ewm(y, span=14)
    raw = np.clip((y_s - 0.06) / 0.12, 0.0, 1.0)
    scale = np.zeros(t_len)
    cur = 0.0
    for t in range(t_len):
        if abs(raw[t] - cur) >= 0.15 or raw[t] in (0.0, 1.0):
            cur = float(raw[t])
        scale[t] = cur
    return base * scale[:, None], 0.0025


def _book_low_turnover(inp: BookInputs, structural: bool) -> tuple[np.ndarray, float]:
    f_obs = _shift(inp.funding_sig, 1)
    liq = _roll(inp.qvol, 30, "median", 20)
    valid = np.isfinite(inp.close) & _hist_ok(inp)
    elig = _topn_mask(liq, valid, 50, 5e5)
    iv = _iv(inp.logret)
    f14 = _roll(f_obs, 14, "mean", 10)
    w_a = _glide(_thirds_weights(-f14, elig & np.isfinite(f14), iv), 14)
    lr = inp.logret.copy()
    if structural:
        beta = _rolling_beta(lr, lr[:, inp.btc_col], 60, 40)
        lr = lr - _shift(beta, 1) * lr[:, inp.btc_col][:, None]
        elig = elig.copy()
        elig[:, inp.btc_col] = False
    lr0 = np.where(np.isfinite(lr), lr, 0.0)
    p = np.where(np.isfinite(inp.close), np.cumsum(lr0, axis=0), np.nan)
    vol = _roll(lr, 30, "std", 20)
    with np.errstate(invalid="ignore", divide="ignore"):
        z60 = np.clip((p - _shift(p, 60)) / (vol * math.sqrt(60.0)), -2.0, 2.0)
        z120 = np.clip((p - _shift(p, 120)) / (vol * math.sqrt(120.0)), -2.0, 2.0)
        zs = 0.5 * (z60 + z120)
        hi = _roll(p, 60, "max", 40)
        lo = _roll(p, 60, "min", 40)
        b60 = np.where(hi > lo, 2.0 * (p - lo) / (hi - lo) - 1.0, 0.0)
        ivb = np.where(np.isfinite(vol) & (vol > 0), 1.0 / vol, np.nan)
    ts = 0.5 * np.tanh(zs) + 0.5 * b60
    ok = elig & np.isfinite(ts) & np.isfinite(ivb)
    budget = np.where(ok, ivb, 0.0).sum(axis=1, keepdims=True)
    ts_w = np.where(ok, ts * ivb, 0.0) / np.where(budget > 0, budget, 1.0)
    xs_w = _thirds_weights(zs, elig, ivb)
    w_b = _glide(np.clip(0.5 * ts_w + 0.5 * xs_w, -0.05, 0.05), 14)
    r_a, r_b = _shadow_returns(w_a, inp), _shadow_returns(w_b, inp)
    v_a, v_b = _roll(r_a, 30, "std", 10), _roll(r_b, 30, "std", 10)
    with np.errstate(invalid="ignore", divide="ignore"):
        a_raw = (1.0 / v_a) / (1.0 / v_a + 1.0 / v_b)
    a_a = np.clip(_ewm(np.where(np.isfinite(a_raw), a_raw, 0.5), span=7), 0.25, 0.75)
    w_n = a_a[:, None] * w_a + (1.0 - a_a)[:, None] * w_b
    r_n = _shadow_returns(w_n, inp)
    vol_n = _roll(r_n, 30, "std", 10) * math.sqrt(365.0)
    vt = np.where(np.isfinite(vol_n), np.clip(0.08 / np.maximum(vol_n, 0.04), 0.0, 2.0), 1.0)
    mlr = inp.logret[:, inp.btc_col]
    with np.errstate(invalid="ignore", divide="ignore"):
        spike = (_roll(mlr, 10, "std", 10) / _roll(mlr, 180, "std", 120)) > 1.5
    t_len, n = w_n.shape
    r = np.where(np.isfinite(inp.ret), inp.ret, 0.0)
    f = np.where(np.isfinite(inp.funding_pnl), inp.funding_pnl, 0.0)
    out = np.zeros_like(w_n)
    eq, peak = 1.0, 1.0
    prev = np.zeros(n)
    for t in range(t_len):
        eq *= 1.0 + float(prev @ r[t]) - float(prev @ f[t])
        peak = max(peak, eq)
        dd = 1.0 - eq / peak
        s_dd = 1.0 if dd <= 0.05 else 0.25 if dd >= 0.12 else 1.0 - 0.75 * (dd - 0.05) / 0.07
        row = w_n[t] * vt[t] * (0.5 if spike[t] else 1.0) * s_dd
        row = np.clip(np.where(np.isfinite(row), row, 0.0), -0.05, 0.05)
        g = float(np.abs(row).sum())
        if g > 2.0:
            row *= 2.0 / g
        out[t] = row
        prev = row
    return out, (0.006 if structural else 0.004)


BOOK_BUILDERS: Mapping[str, Callable[[BookInputs, bool], tuple[np.ndarray, float]]] = MappingProxyType({
    "strategies.funding_persistence": _book_funding_persistence,
    "strategies.orthogonal_factors": _book_orthogonal_factors,
    "strategies.spot_perp_basis": _book_spot_perp_basis,
    "strategies.l1_qp_optimizer": _book_l1_qp,
    "strategies.funding_dispersion_carry": _book_funding_dispersion,
    "strategies.low_turnover_blend": _book_low_turnover,
})
HL_PNL_FUNDING_BOOKS: frozenset[str] = frozenset({"strategies.funding_persistence", "strategies.orthogonal_factors"})


def _book_costs(cfg: UpgradeConfig, stock: bool, alo_saving_bp: Decimal) -> tuple[Decimal, Decimal, dict[str, str]]:
    """One-way bp for (large tier, small tier) under a configuration."""
    with localcontext(_CTX):
        if stock:
            base = XYZ_GROWTH_SIDE_BP if cfg.execution else XYZ_STANDARD_SIDE_BP
            large = small = base
        else:
            large = HL_CORE_TAKER_BP + SLIP_LARGE_BP
            small = HL_CORE_TAKER_BP + SLIP_SMALL_BP
            if cfg.execution:
                large -= alo_saving_bp
                small -= alo_saving_bp
        cross = CENTER_BOOK_STANDALONE_CROSS_FRACTION if cfg.center else Decimal(0)
        large = large * (Decimal(1) - cross)
        small = small * (Decimal(1) - cross)
    return large, small, {"large_tier_one_way_bp": _qs(large), "small_tier_one_way_bp": _qs(small),
                          "center_cross_fraction": _qs(cross)}


def run_book_config(inp: BookInputs, builder: Callable[[BookInputs, bool], tuple[np.ndarray, float]],
                    cfg: UpgradeConfig, alo_saving_bp: Decimal, cache: dict[Any, Any]) -> EngineRun:
    key = (inp.strategy_id, cfg.structural)
    if key not in cache:
        cache[key] = builder(inp, cfg.structural)
    w_struct, band = cache[key]
    w, diag = _finalize_book_weights(w_struct, inp, cfg, band)
    stock = inp.ppy == 252
    large, small, cdiag = _book_costs(cfg, stock, alo_saving_bp)
    run = _simulate_book(w, inp, large, small)
    run.decision_path = w
    run.diagnostics = {**diag, **cdiag, "no_trade_band": _qs(band), "universe": inp.universe_label}
    return run


# ---------------------------------------------------------------------------
# Intraday directional engines (Throne 7) and gold stop-and-reverse
# ---------------------------------------------------------------------------

TREND_RULES: frozenset[str] = frozenset({
    "throne.strategies.breakout_strategy", "throne.strategies.momentum_strategy", "throne.strategies.trend_continuation",
})


@dataclass(frozen=True)
class Indicators:
    atr: np.ndarray
    rsi: np.ndarray
    adx: np.ndarray
    ema20: np.ndarray
    ema21: np.ndarray
    ema50: np.ndarray
    ema55: np.ndarray
    ema100: np.ndarray
    vsma20_prev: np.ndarray
    st_dir: np.ndarray
    st_line: np.ndarray


def compute_indicators(b: BarSeries) -> Indicators:
    c = b.close
    st_dir, st_line = _supertrend_dir(b.high, b.low, c, 22, 3.0)
    return Indicators(
        _atr(b.high, b.low, c, 14), _rsi(c, 14), _adx(b.high, b.low, c, 14), _ewm(c, span=20), _ewm(c, span=21),
        _ewm(c, span=50), _ewm(c, span=55), _ewm(c, span=100), _shift(_roll(b.qvol, 20, "mean"), 1), st_dir, st_line,
    )


def _r_target(c: np.ndarray, d: np.ndarray, stop: np.ndarray, r_mult: float) -> np.ndarray:
    return c + d * r_mult * np.abs(c - stop)


def throne_signals(sid: str, b: BarSeries, ind: Indicators) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compact default-parameter replicas of the seven Throne entry rules -> (direction, stop, target) at bar close."""
    o, h, lo, c, qv = b.open, b.high, b.low, b.close, b.qvol
    atr, rsi, adx = ind.atr, ind.rsi, ind.adx
    body = np.abs(c - o)
    rng = np.maximum(h - lo, 1e-12)
    lw = np.minimum(o, c) - lo
    uw = h - np.maximum(o, c)
    tiny = 1e-12 * c
    with np.errstate(invalid="ignore", divide="ignore"):
        if sid == "throne.strategies.breakout_strategy":
            rh, rl = _shift(_roll(h, 20, "max"), 1), _shift(_roll(lo, 20, "min"), 1)
            consol = (rh - rl) < 4.0 * _shift(atr, 1)
            ok = consol & ((h - lo) >= 1.0 * atr) & (qv > 2.0 * ind.vsma20_prev)
            d = (ok & (c > rh) & (rsi < 75)).astype(np.float64) - (ok & (c < rl) & (rsi > 25)).astype(np.float64)
            stop = c - d * 2.0 * atr
            tgt = c + d * 2.5 * atr  # rr125 repair: target 1.25 x the 2 ATR stop (THRONE_AUDIT defect 1)
        elif sid == "throne.strategies.liquidity_sweep":
            sl, sh = _shift(_roll(lo, 20, "min"), 1), _shift(_roll(h, 20, "max"), 1)
            vol_ok = qv > 2.0 * ind.vsma20_prev
            lng = (lo < sl) & (c > sl) & (lw >= 2.0 * np.maximum(body, tiny)) & vol_ok
            sht = (h > sh) & (c < sh) & (uw >= 2.0 * np.maximum(body, tiny)) & vol_ok
            d = lng.astype(np.float64) - sht.astype(np.float64)
            stop = np.where(d > 0, lo - 0.5 * atr, h + 0.5 * atr)
            tgt = _r_target(c, d, stop, 1.5)
        elif sid == "throne.strategies.mean_reversion_strategy":
            sma, sd = _roll(c, 20, "mean"), _roll(c, 20, "std")
            z = (c - sma) / sd
            lng = (z <= -2.0) & (rsi < 30) & (adx < 25) & ((ind.ema20 - c) >= 1.5 * atr)
            sht = (z >= 2.0) & (rsi > 70) & (adx < 25) & ((c - ind.ema20) >= 1.5 * atr)
            d = lng.astype(np.float64) - sht.astype(np.float64)
            stop = np.where(d > 0, lo - 1.5 * atr, h + 1.5 * atr)
            r1 = _r_target(c, d, stop, 1.0)
            tgt = np.where(np.abs(ind.ema20 - c) >= np.abs(c - stop), ind.ema20, r1)
        elif sid == "throne.strategies.momentum_strategy":
            roc = (c / _shift(c, 10) - 1.0) * 100.0
            acc = roc - _shift(roc, 1)
            slope = (rsi - _shift(rsi, 3)) / 3.0
            vol = qv > 1.8 * ind.vsma20_prev
            cl = ((roc > 1.5).astype(int) + (acc > 0.3).astype(int)
                  + ((rsi >= 45) & (rsi <= 70) & (slope >= 2.0)).astype(int) + vol.astype(int))
            cs = ((roc < -1.5).astype(int) + (acc < -0.3).astype(int)
                  + ((rsi >= 30) & (rsi <= 55) & (slope <= -2.0)).astype(int) + vol.astype(int))
            lng = (ind.ema21 > ind.ema55) & (adx > 20) & (cl >= 2)
            sht = (ind.ema21 < ind.ema55) & (adx > 20) & (cs >= 2)
            d = lng.astype(np.float64) - sht.astype(np.float64)
            stop = np.where(d > 0, _roll(lo, 8, "min") - 1.5 * atr, _roll(h, 8, "max") + 1.5 * atr)
            tgt = _r_target(c, d, stop, 1.5)
        elif sid == "throne.strategies.scalping_strategy":
            vol_ok = qv >= 0.8 * ind.vsma20_prev
            br = body / rng
            rsi_ok = (rsi >= 35) & (rsi <= 65)
            lng = (ind.st_dir > 0) & (ind.ema20 > ind.ema50) & (c > o) & (br >= 0.55) & (uw / rng <= 0.35) & rsi_ok & vol_ok
            sht = (ind.st_dir < 0) & (ind.ema20 < ind.ema50) & (c < o) & (br >= 0.55) & (lw / rng <= 0.35) & rsi_ok & vol_ok
            d = lng.astype(np.float64) - sht.astype(np.float64)
            stop = np.where(d > 0, ind.st_line - 0.5 * atr, ind.st_line + 0.5 * atr)
            tgt = _r_target(c, d, stop, 1.0)
        elif sid == "throne.strategies.sr_fibo_wrapper":
            sup, res = _shift(_roll(lo, 100, "min"), 1), _shift(_roll(h, 100, "max"), 1)
            swh, swl = _shift(_roll(h, 50, "max"), 1), _shift(_roll(lo, 50, "min"), 1)
            fib_l = swh - 0.618 * (swh - swl)
            fib_s = swl + 0.618 * (swh - swl)
            pin_l = lw >= 2.0 * np.maximum(body, tiny)
            pin_s = uw >= 2.0 * np.maximum(body, tiny)
            near_sup = (lo <= sup + 0.5 * atr) & (c > sup)
            near_res = (h >= res - 0.5 * atr) & (c < res)
            near_fl = (ind.ema21 > ind.ema55) & (lo <= fib_l + 0.25 * atr) & (c > fib_l)
            near_fs = (ind.ema21 < ind.ema55) & (h >= fib_s - 0.25 * atr) & (c < fib_s)
            lng = pin_l & ((near_sup & (rsi < 35)) | (near_fl & (rsi < 50)))
            sht = pin_s & ((near_res & (rsi > 65)) | (near_fs & (rsi > 50)))
            d = lng.astype(np.float64) - sht.astype(np.float64)
            lvl = np.where(d > 0, np.where(near_sup, sup, fib_l), np.where(near_res, res, fib_s))
            stop = np.where(d > 0, lvl - 0.5 * atr, lvl + 0.5 * atr)
            tgt = _r_target(c, d, stop, 1.5)
        elif sid == "throne.strategies.trend_continuation":
            up = (ind.ema21 > ind.ema55) & (ind.ema55 > ind.ema100) & (ind.ema21 > _shift(ind.ema21, 5))
            dn = (ind.ema21 < ind.ema55) & (ind.ema55 < ind.ema100) & (ind.ema21 < _shift(ind.ema21, 5))
            imp = (_shift(_roll(c, 30, "max"), 1) - _shift(_roll(c, 30, "min"), 1)) >= 2.0 * atr
            vol = qv > 1.3 * _shift(_roll(qv, 5, "mean"), 1)
            lng = up & (adx > 22) & imp & (lo <= ind.ema21) & (c > ind.ema21) & vol & (rsi < 72)
            sht = dn & (adx > 22) & imp & (h >= ind.ema21) & (c < ind.ema21) & vol & (rsi > 28)
            d = lng.astype(np.float64) - sht.astype(np.float64)
            stop = np.where(d > 0, _roll(lo, 5, "min") - 0.5 * atr, _roll(h, 5, "max") + 0.5 * atr)
            tgt = _r_target(c, d, stop, 1.5)
        else:  # pragma: no cover
            raise ResurrectionLabError("UNKNOWN_RULE", sid)
    d = np.where(np.isfinite(d), d, 0.0)
    d[: 120] = 0.0  # indicator warm-up
    ok = (d != 0) & np.isfinite(stop) & np.isfinite(tgt) & np.isfinite(atr) & (atr > 0)
    return np.where(ok, d, 0.0), stop, tgt


@dataclass(frozen=True)
class DirCosts:
    entry_taker_bp: Decimal
    exit_taker_bp: Decimal
    maker_bp: Decimal  # ALO maker fee + adverse-selection haircut
    half_spread_bp: float
    trade_through_bp: float


def _dir_costs(cfg: UpgradeConfig, legacy_side_bp: Decimal, upgraded_taker_bp: Decimal, large: bool) -> DirCosts:
    with localcontext(_CTX):
        cross = (Decimal(1) - CENTER_BOOK_STANDALONE_CROSS_FRACTION) if cfg.center else Decimal(1)
        if cfg.execution:
            ent = upgraded_taker_bp * cross
            ext = upgraded_taker_bp * cross
            mk = (HL_CORE_MAKER_BP + MAKER_AS_HAIRCUT_BP) * cross
        else:
            ent = legacy_side_bp * cross
            ext = legacy_side_bp * cross
            mk = legacy_side_bp * cross
    hs = float(HALF_SPREAD_LARGE_BP if large else HALF_SPREAD_SMALL_BP)
    return DirCosts(ent, ext, mk, hs, float(TRADE_THROUGH_BP))


def _first_true(mask: np.ndarray) -> int:
    if mask.shape[0] == 0:
        return -1
    i = int(np.argmax(mask))
    return i if mask[i] else -1


def _find_exit(b: BarSeries, atr: np.ndarray, e: int, d: float, entry: float, stop0: float, tgt: float,
               trail_k: float, check_target_entry_bar: bool, maker_target: bool, tt: float) -> tuple[int, float, str]:
    """First exit bar at or after the entry bar. Stop is checked before target; gaps fill at the open."""
    n = b.n
    o, h, lo, c = b.open, b.high, b.low, b.close
    run_best = -np.inf
    j0 = e
    chunk = 512
    while j0 < n:
        j1 = min(n, j0 + chunk)
        if trail_k > 0:
            ref = (c[j0:j1] - d * trail_k * atr[j0:j1]) * d  # in "d-space": larger is tighter
            cm = np.maximum.accumulate(np.r_[run_best, ref])[:-1]  # trail known before each bar (closes through j-1)
            lvl_d = np.maximum(cm, stop0 * d)
            lvl = lvl_d * d
            run_best = max(run_best, float(np.max(ref)))
        else:
            lvl = np.full(j1 - j0, stop0)
        if d > 0:
            stop_hit = lo[j0:j1] <= lvl
            if np.isfinite(tgt):
                thr = tgt * (1.0 + tt * 1e-4) if maker_target else tgt
                tgt_hit = h[j0:j1] > thr if maker_target else h[j0:j1] >= thr
            else:
                tgt_hit = np.zeros(j1 - j0, dtype=bool)
        else:
            stop_hit = h[j0:j1] >= lvl
            if np.isfinite(tgt):
                thr = tgt * (1.0 - tt * 1e-4) if maker_target else tgt
                tgt_hit = lo[j0:j1] < thr if maker_target else lo[j0:j1] <= thr
            else:
                tgt_hit = np.zeros(j1 - j0, dtype=bool)
        if j0 == e and not check_target_entry_bar:
            tgt_hit[0] = False
        fs, ft = _first_true(stop_hit), _first_true(tgt_hit)
        if fs >= 0 and (ft < 0 or fs <= ft):
            j = j0 + fs
            level = float(lvl[fs])
            if j == e:
                return j, level, "stop"
            px = min(o[j], level) if d > 0 else max(o[j], level)
            return j, float(px), "stop"
        if ft >= 0:
            j = j0 + ft
            px = max(o[j], tgt) if d > 0 else min(o[j], tgt)
            if j == e:
                px = tgt
            return j, float(px), "target"
        j0 = j1
    return n - 1, float(c[n - 1]), "end"


@dataclass
class _DirState:
    exposure: np.ndarray
    pnl: np.ndarray
    trade_pnls: list[float]
    trades: int = 0
    missed_alo: int = 0
    vetoed: int = 0
    exits: dict[str, int] = field(default_factory=lambda: {"stop": 0, "target": 0, "end": 0})


def simulate_directional(b: BarSeries, ind: Indicators, ov: BarOverlays, sig: tuple[np.ndarray, np.ndarray, np.ndarray],
                         cfg: UpgradeConfig, trend_rule: bool, costs: DirCosts, ledger: CostLedger, day_of_bar: np.ndarray,
                         turnover: np.ndarray) -> _DirState:
    """One position per coin and rule; signal at bar t close fills at bar t+1."""
    d_arr, stop_arr, tgt_arr = sig
    n = b.n
    st = _DirState(np.zeros(n), np.zeros(n), [])
    o, h, lo, c = b.open, b.high, b.low, b.close
    free = 0
    for t in np.flatnonzero(d_arr != 0):
        t = int(t)
        if t < free or t + 1 >= n:
            continue
        d = float(d_arr[t])
        if cfg.toxicity and (ov.toxic[t] or ov.cascade[t]):
            st.vetoed += 1
            continue
        mult = 1.0
        if cfg.regime:
            mult *= float(ov.regime[t])
        if cfg.bocpd:
            mult *= float(ov.sizing[t])
        e = t + 1
        if cfg.execution:
            lim = c[t] * (1.0 - d * costs.half_spread_bp * 1e-4)
            through = lo[e] < lim * (1.0 - costs.trade_through_bp * 1e-4) if d > 0 else h[e] > lim * (1.0 + costs.trade_through_bp * 1e-4)
            if not through:
                st.missed_alo += 1
                continue
            entry, entry_bp = float(lim), costs.maker_bp
        else:
            entry, entry_bp = float(o[e]), costs.entry_taker_bp
        if cfg.stop:
            # 4x ATR, never tighter than the rule's own stop: an upgrade may only widen a stop.
            atr_t = float(ind.atr[t])
            dist = max(4.0 * atr_t, abs(entry - float(stop_arr[t])))
            stop0 = entry - d * dist
            tgt = float("nan") if trend_rule else float(tgt_arr[t])
            trail_k = dist / atr_t
        else:
            stop0, tgt, trail_k = float(stop_arr[t]), float(tgt_arr[t]), 0.0
        if d > 0 and not (stop0 < entry and (not math.isfinite(tgt) or tgt > entry)):
            continue
        if d < 0 and not (stop0 > entry and (not math.isfinite(tgt) or tgt < entry)):
            continue
        risk = abs(entry - stop0) / entry
        if risk <= 1e-6:
            continue
        notional = min(RISK_PER_TRADE / risk, MAX_TRADE_NOTIONAL) * mult
        if notional <= 0:
            continue
        x, px, kind = _find_exit(b, ind.atr, e, d, entry, stop0, tgt, trail_k,
                                 check_target_entry_bar=not cfg.execution, maker_target=cfg.execution, tt=costs.trade_through_bp)
        scale = d * notional / entry
        if x == e:
            st.pnl[e] += scale * (px - entry)
        else:
            st.pnl[e] += scale * (c[e] - entry)
            if x - 1 > e:
                st.pnl[e + 1:x] += scale * (c[e + 1:x] - c[e:x - 1])
            st.pnl[x] += scale * (px - c[x - 1])
        st.exposure[e:x] += d * notional
        exit_bp = costs.maker_bp if (kind == "target" and cfg.execution) else costs.exit_taker_bp
        ledger.charge(int(day_of_bar[e]), notional, entry_bp)
        ledger.charge(int(day_of_bar[x]), notional, exit_bp)
        turnover[int(day_of_bar[e])] += notional
        turnover[int(day_of_bar[x])] += notional
        with localcontext(_CTX):
            fee = float((entry_bp + exit_bp) / Decimal(10_000)) * notional
        st.trade_pnls.append(scale * (px - entry) - fee)
        st.trades += 1
        st.exits[kind] += 1
        free = x + 1
    return st


def _day_index(t_ms: np.ndarray, day0: np.datetime64) -> np.ndarray:
    return ((t_ms // SECONDS_DAY_MS) - int(day0.astype(np.int64))).astype(np.int64)


def _window_bars(b: BarSeries, spec: ArchivedSpec, real_windows: bool) -> BarSeries:
    if not (real_windows and spec.dev_window is not None):
        return b
    lo_ms = int(np.datetime64(spec.dev_window[0], "ms").astype(np.int64))
    hi_ms = int((np.datetime64(spec.dev_window[1], "D") + 1).astype("datetime64[ms]").astype(np.int64))
    m = (b.t_ms >= lo_ms) & (b.t_ms < hi_ms)
    if int(m.sum()) < 500:
        raise ResurrectionLabError("INSUFFICIENT_DATA", f"{spec.strategy_id}: too few bars of {b.symbol} in window")
    tb = b.tbq[m] if b.tbq is not None else None
    return BarSeries(b.symbol, b.t_ms[m], b.bar_ms, b.open[m], b.high[m], b.low[m], b.close[m], b.qvol[m], tb)


@dataclass
class IntradayContext:
    bars: tuple[BarSeries, ...]
    indicators: dict[str, Indicators]
    overlays: dict[str, BarOverlays]
    day0: np.datetime64
    n_days: int
    origin: str


def build_intraday_context(series: Sequence[BarSeries], spec: ArchivedSpec, real_windows: bool,
                           regime_dates: np.ndarray, regime_mult: np.ndarray, origin: str,
                           need_indicators: bool = True) -> IntradayContext:
    bars = tuple(_window_bars(b, spec, real_windows) for b in series)
    if not bars:
        raise ResurrectionLabError("INSUFFICIENT_DATA", f"{spec.strategy_id}: no bar series")
    d_lo = min(int(b.t_ms[0] // SECONDS_DAY_MS) for b in bars)
    d_hi = max(int(b.t_ms[-1] // SECONDS_DAY_MS) for b in bars)
    day0 = np.datetime64(d_lo, "D")
    inds = {b.symbol: compute_indicators(b) for b in bars} if need_indicators else {}
    ovs = {b.symbol: bar_overlays(b, regime_dates, regime_mult) for b in bars}
    return IntradayContext(bars, inds, ovs, day0, d_hi - d_lo + 1, origin)


def _daily_from_bars(ctx: IntradayContext, pnls: Sequence[tuple[BarSeries, np.ndarray]], ledger: CostLedger,
                     turnover_by_day: np.ndarray, trade_pnls: Sequence[float], trades: int, basis: str) -> EngineRun:
    gross = np.zeros(ctx.n_days)
    for b, pnl in pnls:
        gross += np.bincount(_day_index(b.t_ms, ctx.day0), weights=pnl, minlength=ctx.n_days)
    cost = ledger.as_float()
    net = gross - cost
    dates = ctx.day0 + np.arange(ctx.n_days)
    tp = np.asarray(trade_pnls, dtype=np.float64) if len(trade_pnls) else np.zeros(1)
    return EngineRun(dates, net, cost, ledger.total, turnover_by_day, tp, trades, 365, basis)


def run_throne_config(sid: str, ctx: IntradayContext, cfg: UpgradeConfig, sig_cache: dict[Any, Any]) -> EngineRun:
    ledger = CostLedger(ctx.n_days)
    pnls = []
    turnover = np.zeros(ctx.n_days)
    trade_pnls: list[float] = []
    trades = missed = vetoed = 0
    exits = {"stop": 0, "target": 0, "end": 0}
    paths = []
    for b in ctx.bars:
        key = (sid, b.symbol)
        if key not in sig_cache:
            sig_cache[key] = throne_signals(sid, b, ctx.indicators[b.symbol])
        large = b.symbol in LARGE_TIER_COINS
        costs = _dir_costs(cfg, THRONE_SIDE_BP, HL_CORE_TAKER_BP + (SLIP_LARGE_BP if large else SLIP_SMALL_BP), large)
        day = _day_index(b.t_ms, ctx.day0)
        st = simulate_directional(b, ctx.indicators[b.symbol], ctx.overlays[b.symbol], sig_cache[key], cfg,
                                  sid in TREND_RULES, costs, ledger, day, turnover)
        pnls.append((b, st.pnl))
        trade_pnls.extend(st.trade_pnls)
        trades += st.trades
        missed += st.missed_alo
        vetoed += st.vetoed
        for k in exits:
            exits[k] += st.exits[k]
        paths.append(st.exposure)
    run = _daily_from_bars(ctx, pnls, ledger, turnover, trade_pnls, trades, "per_trade_net")
    run.decision_path = np.concatenate(paths)
    run.diagnostics = {
        "coins": [b.symbol for b in ctx.bars], "bar": "15m", "trades": trades, "alo_missed_entries": missed,
        "toxicity_vetoed_entries": vetoed, "exits_stop": exits["stop"], "exits_target": exits["target"],
        "exits_end": exits["end"], "vpin_method": ctx.overlays[ctx.bars[0].symbol].vpin_method,
    }
    return run


SESSION_START_H, SESSION_END_H = 7, 20  # London open to NY afternoon, UTC


def run_gold_sar_config(ctx: IntradayContext, cfg: UpgradeConfig, gold_regime: tuple[np.ndarray, np.ndarray]) -> EngineRun:
    """Always-in stop-and-reverse on PAXG. A virtual SAR runs; real exposure per segment carries the overlays."""
    b = ctx.bars[0]
    ind = ctx.indicators[b.symbol]
    ov = ctx.overlays[b.symbol]
    n = b.n
    o, c = b.open, b.close
    k = 4.0 if cfg.stop else 1.5
    with localcontext(_CTX):
        side_bp = (HL_CORE_TAKER_BP + SLIP_LARGE_BP) if cfg.execution else (BINANCE_USDM_TAKER_BP + SLIP_LARGE_BP)
        if cfg.center:
            side_bp = side_bp * (Decimal(1) - CENTER_BOOK_STANDALONE_CROSS_FRACTION)
    day = _day_index(b.t_ms, ctx.day0)
    reg = np.ones(n)
    if cfg.regime:
        days = (b.t_ms // SECONDS_DAY_MS).astype("datetime64[D]")
        reg, _ = _lookup_daily(gold_regime[0], gold_regime[1], days, lag_days=1)
    hour = (b.t_ms // HOUR_MS) % 24
    in_session = (hour >= SESSION_START_H) & (hour < SESSION_END_H)
    ledger = CostLedger(ctx.n_days)
    exposure = np.zeros(n)
    pnl = np.zeros(n)
    seg_pnls: list[float] = []
    e = 30
    d = 1.0 if c[e] >= ind.ema50[e] else -1.0
    entry = float(c[e])
    cur = 0.0
    segments = 0
    while e < n - 1:
        size = 1.0
        if cfg.structural and not in_session[e]:
            size = 0.0
        if cfg.toxicity and (ov.cascade[e] or ov.toxic[e]):
            size = 0.0
        if cfg.regime:
            size *= float(reg[e])
        if cfg.bocpd:
            size *= float(ov.sizing[e])
        new = d * size
        ledger.charge(int(day[e]), abs(new - cur), side_bp)
        cur = new
        stop0 = entry - d * k * float(ind.atr[e])
        x, px, _ = _find_exit(b, ind.atr, e + 1, d, entry, stop0, float("nan"), k, False, False, 0.0)
        if x < e + 1:
            break
        scale = cur / entry
        pnl[e] += scale * (c[e] - entry)
        if x - 1 > e:
            pnl[e + 1:x] += scale * (c[e + 1:x] - c[e:x - 1])
        pnl[x] += scale * (px - c[x - 1])
        exposure[e:x] = cur
        seg_pnls.append(scale * (px - entry))
        segments += 1
        if x >= n - 1:
            ledger.charge(int(day[n - 1]), abs(cur), side_bp)
            break
        e, entry, d = x, float(px), -d
    turnover = np.bincount(day, weights=np.abs(np.diff(np.r_[0.0, exposure])), minlength=ctx.n_days)
    run = _daily_from_bars(ctx, [(b, pnl)], ledger, turnover, seg_pnls, segments, "per_segment_gross")
    run.decision_path = exposure
    run.diagnostics = {"bar": "5m", "segments": segments, "atr_mult": _qs(k, 1), "side_cost_bp": _qs(side_bp),
                       "session_filter_utc": f"{SESSION_START_H:02d}:00-{SESSION_END_H:02d}:00" if cfg.structural else "none",
                       "vpin_method": ov.vpin_method}
    return run


# ---------------------------------------------------------------------------
# Execution overlays: carry_maker24 (HL_EDGE 145) and carry_maker_bounded (HL_EDGE 149)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MakerAlgo:
    name: str
    horizon_bars: int  # 5-minute bars
    reprice_bp: float
    max_reprices: int
    abort_bp: float  # arrival-anchored hard abort to taker (inf = none)


EXEC_ALGOS: Mapping[str, tuple[MakerAlgo, MakerAlgo]] = MappingProxyType({
    "strategies.carry_maker24": (
        MakerAlgo("maker24_unbounded", 288, 15.0, 24, float("inf")),
        MakerAlgo("maker24_bounded_gated", 288, 15.0, 6, 25.0),
    ),
    "strategies.carry_maker_bounded": (
        MakerAlgo("bounded_4h", 48, 5.0, 2, 15.0),
        MakerAlgo("bounded_4h_gated", 48, 5.0, 2, 10.0),
    ),
})
REAL_TAPE_ANCHOR_BP: Mapping[str, Decimal] = MappingProxyType({
    "strategies.carry_maker24": REAL_TAPE_MAKER24_MEAN_SAVING_BP,
    "strategies.carry_maker_bounded": REAL_TAPE_BOUNDED_MEAN_SAVING_BP,
})
ACT_POST, ACT_FILL, ACT_REPEG, ACT_ABORT, ACT_TOXIC_SWEEP, ACT_DEADLINE, ACT_GATE_TAKER = 1, 2, 3, 4, 5, 6, 7


@dataclass(frozen=True)
class WindowResult:
    coin: int
    day: int
    side: int
    arrival_bar: int
    passive: bool  # went through the passive path (not gated straight to taker)
    maker_filled: bool
    aborted: bool
    saving_bp: float  # taker IS - algo IS (raw bar simulation)
    algo_is_bp: float
    actions: tuple[tuple[int, int, float], ...]  # (bar, code, price)


def _maker_window(b: BarSeries, ov: BarOverlays, i0: int, side: int, algo: MakerAlgo, cfg: UpgradeConfig,
                  hs_bp: float, taker_is_bp: float, tt_bp: float, maker_bp: float) -> tuple[bool, bool, bool, float, list[tuple[int, int, float]]]:
    """One parent order from arrival bar i0. Returns (passive, maker_filled, aborted, algo_is_bp, actions)."""
    o, h, lo, c = b.open, b.high, b.low, b.close
    m0 = float(o[i0])
    prev = i0 - 1
    if cfg.toxicity and (ov.toxic[prev] or ov.cascade[prev]):
        return False, False, False, taker_is_bp, [(prev, ACT_GATE_TAKER, m0)]
    if cfg.bocpd and ov.cp_prob[prev] > 0.5:
        return False, False, False, taker_is_bp, [(prev, ACT_GATE_TAKER, m0)]
    abort_bp = algo.abort_bp
    if cfg.regime and ov.regime[prev] < 1.0 and math.isfinite(abort_bp):
        abort_bp *= 0.5
    end = min(b.n, i0 + algo.horizon_bars)
    lim = m0 * (1.0 - side * hs_bp * 1e-4)
    actions: list[tuple[int, int, float]] = [(i0, ACT_POST, lim)]
    reprices = 0
    j0 = i0
    while j0 < end:
        seg = slice(j0, end)
        if side > 0:
            fill = lo[seg] < lim * (1.0 - tt_bp * 1e-4)
        else:
            fill = h[seg] > lim * (1.0 + tt_bp * 1e-4)
        drift_arr = side * (c[seg] / m0 - 1.0) * 1e4
        abort = drift_arr >= abort_bp if math.isfinite(abort_bp) else np.zeros(end - j0, dtype=bool)
        tox = (ov.toxic[seg] | ov.cascade[seg]) if cfg.toxicity else np.zeros(end - j0, dtype=bool)
        rep = (side * (c[seg] / lim - 1.0) * 1e4 > algo.reprice_bp) if reprices < algo.max_reprices else np.zeros(end - j0, dtype=bool)
        cands = [(_first_true(fill), 0), (_first_true(abort), 1), (_first_true(tox), 2), (_first_true(rep), 3)]
        hits = [(k, pri) for k, pri in cands if k >= 0]
        if not hits:
            break
        k, pri = min(hits)
        j = j0 + k
        if pri == 0:
            actions.append((j, ACT_FILL, lim))
            return True, True, False, side * (lim / m0 - 1.0) * 1e4 + maker_bp, actions
        if pri in (1, 2):
            px = float(c[j])
            actions.append((j, ACT_ABORT if pri == 1 else ACT_TOXIC_SWEEP, px))
            return True, False, True, side * (px / m0 - 1.0) * 1e4 + taker_is_bp, actions
        lim = float(c[j]) * (1.0 - side * hs_bp * 1e-4)
        reprices += 1
        actions.append((j, ACT_REPEG, lim))
        j0 = j + 1
    last = end - 1
    px = float(c[last])
    actions.append((last, ACT_DEADLINE, px))
    return True, False, False, side * (px / m0 - 1.0) * 1e4 + taker_is_bp, actions


def simulate_exec_windows(ctx: IntradayContext, algo: MakerAlgo, cfg: UpgradeConfig) -> list[WindowResult]:
    out: list[WindowResult] = []
    for ci, b in enumerate(ctx.bars):
        ov = ctx.overlays[b.symbol]
        large = b.symbol in LARGE_TIER_COINS
        hs = float(HALF_SPREAD_LARGE_BP if large else HALF_SPREAD_SMALL_BP)
        taker_is = float(HL_CORE_TAKER_BP + (SLIP_LARGE_BP if large else SLIP_SMALL_BP))
        maker_bp = float(HL_CORE_MAKER_BP + MAKER_AS_HAIRCUT_BP)
        starts = np.flatnonzero((b.t_ms % SECONDS_DAY_MS) == 0)
        day = _day_index(b.t_ms, ctx.day0)
        for i0 in starts:
            i0 = int(i0)
            if i0 < 1 or i0 + 12 >= b.n:
                continue
            for side in (1, -1):
                # The archived engine IS the maker algorithm: legacy stays passive; only the ablation routes to taker.
                if not (cfg.execution or cfg.is_legacy):
                    out.append(WindowResult(ci, int(day[i0]), side, i0, False, False, False, 0.0, taker_is,
                                            ((i0, ACT_GATE_TAKER, float(b.open[i0])),)))
                    continue
                passive, filled, aborted, is_bp, acts = _maker_window(b, ov, i0, side, algo, cfg, hs, taker_is,
                                                                      float(TRADE_THROUGH_BP), maker_bp)
                out.append(WindowResult(ci, int(day[i0]), side, i0, passive, filled, aborted, taker_is - is_bp, is_bp,
                                        tuple(acts)))
    out.sort(key=lambda w: (w.day, w.coin, -w.side))  # chronological, so in-sample means really are early
    return out


def run_exec_config(sid: str, ctx: IntradayContext, cfg: UpgradeConfig, bias_bp: float) -> EngineRun:
    legacy_algo, upgraded_algo = EXEC_ALGOS[sid]
    algo = upgraded_algo if cfg.structural else legacy_algo
    wins = simulate_exec_windows(ctx, algo, cfg)
    if not wins:
        raise ResurrectionLabError("INSUFFICIENT_DATA", f"{sid}: no execution windows")
    n_days = ctx.n_days
    sav = np.array([w.saving_bp - (bias_bp if w.passive else 0.0) for w in wins])
    is_bp = np.array([w.algo_is_bp + (bias_bp if w.passive else 0.0) for w in wins])
    days = np.array([w.day for w in wins], dtype=np.int64)
    cnt = np.bincount(days, minlength=n_days).astype(np.float64)
    day_sav = np.bincount(days, weights=sav, minlength=n_days)
    day_is = np.bincount(days, weights=is_bp, minlength=n_days)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_sav = np.where(cnt > 0, day_sav / np.maximum(cnt, 1.0), 0.0)
        mean_is = np.where(cnt > 0, day_is / np.maximum(cnt, 1.0), 0.0)
    ref_daily = float(REF_CARRY_TURNOVER_ANN) / 365.0
    ledger = CostLedger(n_days)
    for d in np.flatnonzero(cnt > 0):
        ledger.charge(int(d), ref_daily, _dec(round(float(mean_is[d]), 9)))
    net = mean_sav * 1e-4 * ref_daily
    keep = np.flatnonzero(cnt > 0)
    first, last = int(keep[0]), int(keep[-1]) + 1
    dates = ctx.day0 + np.arange(n_days)
    cost = ledger.as_float()
    with localcontext(_CTX):
        total = sum(ledger.by_day[first:last], Decimal(0))
    run = EngineRun(dates[first:last], net[first:last], cost[first:last], total,
                    np.full(last - first, ref_daily), sav.copy(), len(wins), 365, "per_window_saving_bp")
    path = [(w.coin, a[0], a[1], a[2]) for w in wins for a in w.actions]
    run.decision_path = np.array(path, dtype=np.float64) if path else np.zeros((0, 4))
    passive = [w for w in wins if w.passive]
    buys = sav[np.array([w.side > 0 for w in wins])]
    sells = sav[np.array([w.side < 0 for w in wins])]
    sd = float(np.std(sav, ddof=1)) if sav.shape[0] > 1 else 0.0
    q5 = float(np.quantile(sav, 0.05))
    run.diagnostics = {
        "algo": algo.name, "windows": len(wins), "passive_windows": len(passive),
        "maker_fill_ratio_pct": _qs(100.0 * sum(w.maker_filled for w in passive) / max(1, len(passive))),
        "abort_or_sweep_rate_pct": _qs(100.0 * sum(w.aborted for w in passive) / max(1, len(passive))),
        "gated_to_taker_pct": _qs(100.0 * (len(wins) - len(passive)) / len(wins)),
        "mean_saving_bp_anchored": _qs(float(sav.mean())),
        "median_saving_bp_anchored": _qs(float(np.median(sav))),
        "cvar5_saving_bp_anchored": _qs(float(sav[sav <= q5].mean())),
        "window_t_stat": _qs(float(sav.mean()) / (sd / math.sqrt(sav.shape[0])) if sd > 0 else 0.0),
        "buy_mean_bp": _qs(float(buys.mean()) if buys.size else 0.0),
        "sell_mean_bp": _qs(float(sells.mean()) if sells.size else 0.0),
        "real_tape_bias_removed_bp": _qs(bias_bp),
        "raw_sim_mean_saving_bp": _qs(float(np.mean([w.saving_bp for w in wins]))),
        "ref_turnover_ann": _qs(REF_CARRY_TURNOVER_ANN),
    }
    return run


def exec_bias_bp(sid: str, ctx: IntradayContext) -> float:
    """Bar-simulation bias of the legacy algorithm vs its real-tape mean (difference-in-differences anchor)."""
    wins = simulate_exec_windows(ctx, EXEC_ALGOS[sid][0], CFG_LEGACY)
    raw = float(np.mean([w.saving_bp for w in wins])) if wins else 0.0
    return raw - float(REAL_TAPE_ANCHOR_BP[sid])


def alo_book_saving_bp(run_upgraded_bounded: EngineRun) -> tuple[Decimal, dict[str, str]]:
    """Maker saving credited to daily books: anchored in-sample mean of the gated bounded algo, in [0, 1.5] bp."""
    sav = run_upgraded_bounded.trade_pnls
    n_is = max(1, int(math.floor(sav.shape[0] * IS_FRACTION)))
    raw = float(np.mean(sav[:n_is]))
    applied = _clamp_f(raw, 0.0, float(ALO_BOOK_SAVING_CAP_BP))
    d = _dec(round(applied, 6))
    return d, {"in_sample_anchored_mean_bp": _qs(raw), "applied_bp": _qs(d), "cap_bp": _qs(ALO_BOOK_SAVING_CAP_BP),
               "floor_bp": "0.0000", "source": "strategies.carry_maker_bounded wave34_upgraded, first 60 % of windows"}


# ---------------------------------------------------------------------------
# HL market maker (strategies.hl_mm.policy) and stop grid (strategies.stopgrid)
# ---------------------------------------------------------------------------

MM_UNIT = 0.25  # one quote = a quarter of the inventory-cap notional (cap = 4 quotes)
MM_CAP_UNITS = 4.0


def _mm_coin(b: BarSeries, ov: BarOverlays, cfg: UpgradeConfig, day: np.ndarray, ledger: CostLedger,
             turnover: np.ndarray, n_coins: int) -> tuple[np.ndarray, np.ndarray, int]:
    n = b.n
    large = b.symbol in LARGE_TIER_COINS
    hs = float(HALF_SPREAD_LARGE_BP if large else HALF_SPREAD_SMALL_BP)
    with localcontext(_CTX):
        maker_bp = HL_CORE_MAKER_BP + MAKER_AS_HAIRCUT_BP
        taker_bp = HL_CORE_TAKER_BP + (SLIP_LARGE_BP if large else SLIP_SMALL_BP)
    maker_f = float(maker_bp)
    tt = float(TRADE_THROUGH_BP) * 1e-4
    lr = np.log(b.close / _shift(b.close, 1))
    sig = _ewma_sigma_forecast(lr)
    sig_next_bp = np.r_[sig[1:], sig[-1]] * 1e4  # forecast for bar t+1, known at the close of t
    buy_frac = (b.tbq / np.maximum(b.qvol, 1e-12)) if b.tbq is not None else np.full(n, 0.5)
    c, h, lo = b.close.tolist(), b.high.tolist(), b.low.tolist()
    sg, bf = sig_next_bp.tolist(), buy_frac.tolist()
    reg, siz, cp = ov.regime.tolist(), ov.sizing.tolist(), ov.cp_prob.tolist()
    tox, cas = ov.toxic.tolist(), ov.cascade.tolist()
    dl = day.tolist()
    pnl = np.zeros(n)
    inv_path = np.zeros(n)
    inv = 0.0
    fills = 0
    scale = MM_UNIT / n_coins
    for t in range(60, n - 1):
        size = 1.0
        if cfg.regime:
            size *= reg[t]
        if cfg.bocpd:
            size *= siz[t]
        e = (maker_f + 0.5 * sg[t]) if cfg.structural else hs
        if cfg.bocpd and cp[t] > 0.5:
            e *= 2.0
        k_inv = 0.5 * e if cfg.structural else 1.0
        fair = c[t] * (1.0 - k_inv * inv / MM_CAP_UNITS * 1e-4)
        bid = fair * (1.0 - e * 1e-4)
        ask = fair * (1.0 + e * 1e-4)
        q_bid = inv < MM_CAP_UNITS
        q_ask = inv > -MM_CAP_UNITS
        if cfg.structural and tox[t]:
            if bf[t] > 0.5:
                q_ask = False
            else:
                q_bid = False
        if cfg.toxicity and cas[t]:
            q_bid = q_bid and inv < 0.0
            q_ask = q_ask and inv > 0.0
        j = t + 1
        p = scale * inv * (c[j] / c[t] - 1.0)
        if q_bid and size > 0 and lo[j] < bid * (1.0 - tt):
            inv += size
            p += scale * size * (c[j] / bid - 1.0)
            ledger.charge(dl[j], scale * size, maker_bp)
            turnover[dl[j]] += scale * size
            fills += 1
        if q_ask and size > 0 and h[j] > ask * (1.0 + tt):
            inv -= size
            p += scale * size * (1.0 - c[j] / ask)
            ledger.charge(dl[j], scale * size, maker_bp)
            turnover[dl[j]] += scale * size
            fills += 1
        pnl[j] += p
        inv_path[j] = inv
    if inv != 0.0:
        ledger.charge(dl[n - 1], scale * abs(inv), taker_bp)
    return pnl, inv_path, fills


def run_mm_config(ctx: IntradayContext, cfg: UpgradeConfig) -> EngineRun:
    ledger = CostLedger(ctx.n_days)
    turnover = np.zeros(ctx.n_days)
    pnls, paths, fills = [], [], 0
    for b in ctx.bars:
        day = _day_index(b.t_ms, ctx.day0)
        pnl, inv, f = _mm_coin(b, ctx.overlays[b.symbol], cfg, day, ledger, turnover, len(ctx.bars))
        pnls.append((b, pnl))
        paths.append(inv)
        fills += f
    run = _daily_from_bars(ctx, pnls, ledger, turnover, [], fills, "daily_net")
    run.trade_pnls = run.net.copy()
    run.decision_path = np.concatenate(paths)
    run.diagnostics = {"coins": [b.symbol for b in ctx.bars], "bar": "5m", "fills": fills,
                       "quote_edge": "maker fee + AS haircut + 0.5 sigma" if cfg.structural else "one-tick touch half-spread",
                       "price_source": "Binance 5m bars as the HL book proxy (single venue: Binance lead-lag not reconstructible)"}
    return run


def _grid_coin(b: BarSeries, ind: Indicators, ov: BarOverlays, cfg: UpgradeConfig, day: np.ndarray, ledger: CostLedger,
               turnover: np.ndarray, n_coins: int) -> tuple[np.ndarray, np.ndarray, int, int]:
    n = b.n
    large = b.symbol in LARGE_TIER_COINS
    with localcontext(_CTX):
        cross = (Decimal(1) - CENTER_BOOK_STANDALONE_CROSS_FRACTION) if cfg.center else Decimal(1)
        taker_bp = (HL_CORE_TAKER_BP + (SLIP_LARGE_BP if large else SLIP_SMALL_BP)) * cross
        maker_bp = (HL_CORE_MAKER_BP + MAKER_AS_HAIRCUT_BP) * cross
    tt = float(TRADE_THROUGH_BP) * 1e-4
    if cfg.structural:
        levels = 5
        mult = [1.0] * levels
    else:
        levels = 10
        mult = [float(2 ** math.ceil(k / 2)) for k in range(levels)]
    unit = 1.0 / sum(mult) / n_coins
    o, h, lo, c = b.open.tolist(), b.high.tolist(), b.low.tolist(), b.close.tolist()
    atr = ind.atr.tolist()
    reg, siz, cp = ov.regime.tolist(), ov.sizing.tolist(), ov.cp_prob.tolist()
    tox, cas = ov.toxic.tolist(), ov.cascade.tolist()
    dl = day.tolist()
    last_of_day = np.r_[day[1:] != day[:-1], True].tolist()
    pnl = np.zeros(n)
    expo = np.zeros(n)
    positions: list[list[float]] = []  # [side, entry, qty, tp, open_bar]
    active = False
    a = s = size = trail = 0.0
    trail_sign = 0
    kb = ks = nfill = 0
    realized = prev_eq = 0.0
    grids = fills = 0

    def _close(pos: list[float], px: float, bp: Decimal, j: int) -> float:
        side, entry, q = pos[0], pos[1], pos[2]
        ledger.charge(dl[j], q, bp)
        turnover[dl[j]] += q
        return q * side * (px - entry) / entry

    for j in range(60, n):
        if active:
            oj, hj, lj, cj = o[j], h[j], lo[j], c[j]
            while kb < levels:
                lvl = a + (1 + kb) * s
                if hj < lvl:
                    break
                px = max(oj, lvl)
                q = unit * mult[kb] * size
                positions.append([1.0, px, q, px + 2.0 * s, float(j)])
                ledger.charge(dl[j], q, taker_bp)
                turnover[dl[j]] += q
                kb += 1
                nfill += 1
                fills += 1
            while ks < levels:
                lvl = a - (1 + ks) * s
                if lj > lvl:
                    break
                px = min(oj, lvl)
                q = unit * mult[ks] * size
                positions.append([-1.0, px, q, px - 2.0 * s, float(j)])
                ledger.charge(dl[j], q, taker_bp)
                turnover[dl[j]] += q
                ks += 1
                nfill += 1
                fills += 1
            if not cfg.stop:
                keep = []
                for pos in positions:
                    if pos[4] < j and ((pos[0] > 0 and hj > pos[3] * (1.0 + tt)) or (pos[0] < 0 and lj < pos[3] * (1.0 - tt))):
                        realized += _close(pos, pos[3], maker_bp, j)
                    else:
                        keep.append(pos)
                positions = keep
            elif positions and trail_sign != 0:
                net = sum(p[0] * p[2] for p in positions)
                sgn = 1 if net > 0 else -1 if net < 0 else 0
                if sgn == trail_sign and ((sgn > 0 and lj <= trail) or (sgn < 0 and hj >= trail)):
                    px = min(oj, trail) if sgn > 0 else max(oj, trail)
                    for pos in positions:
                        realized += _close(pos, px, taker_bp, j)
                    positions = []
            if last_of_day[j] and positions:
                for pos in positions:
                    realized += _close(pos, cj, taker_bp, j)
                positions = []
                active = False
            elif last_of_day[j] or (nfill > 0 and not positions):
                active = False
            if cfg.stop and positions:
                net = sum(p[0] * p[2] for p in positions)
                sgn = 1 if net > 0 else -1 if net < 0 else 0
                if sgn == 0:
                    trail_sign = 0
                else:
                    ref = cj - 4.0 * atr[j] if sgn > 0 else cj + 4.0 * atr[j]
                    if sgn != trail_sign:
                        trail, trail_sign = ref, sgn
                    else:
                        trail = max(trail, ref) if sgn > 0 else min(trail, ref)
            else:
                trail_sign = 0
        elif not last_of_day[j]:
            ok = not (cfg.bocpd and cp[j] > 0.5) and not (cfg.toxicity and (tox[j] or cas[j]))
            step = atr[j] if cfg.structural else c[j] * 8e-4
            if ok and step > 0:
                a, s = c[j], step
                size = (reg[j] if cfg.regime else 1.0) * (siz[j] if cfg.bocpd else 1.0)
                kb = ks = nfill = 0
                positions = []
                trail, trail_sign = 0.0, 0
                active = size > 0
                grids += 1
        cj = c[j]
        unreal = sum(p[2] * p[0] * (cj - p[1]) / p[1] for p in positions)
        eq = realized + unreal
        pnl[j] = eq - prev_eq
        prev_eq = eq
        expo[j] = sum(p[0] * p[2] for p in positions)
    return pnl, expo, fills, grids


def run_grid_config(ctx: IntradayContext, cfg: UpgradeConfig) -> EngineRun:
    ledger = CostLedger(ctx.n_days)
    turnover = np.zeros(ctx.n_days)
    pnls, paths = [], []
    fills = grids = 0
    for b in ctx.bars:
        day = _day_index(b.t_ms, ctx.day0)
        pnl, expo, f, g = _grid_coin(b, ctx.indicators[b.symbol], ctx.overlays[b.symbol], cfg, day, ledger, turnover, len(ctx.bars))
        pnls.append((b, pnl))
        paths.append(expo)
        fills += f
        grids += g
    run = _daily_from_bars(ctx, pnls, ledger, turnover, [], fills, "daily_net")
    run.trade_pnls = run.net.copy()
    run.decision_path = np.concatenate(paths)
    run.diagnostics = {"coins": [b.symbol for b in ctx.bars], "bar": "15m", "fills": fills, "grids_started": grids,
                       "step": "1x ATR(14)" if cfg.structural else "8 bp of anchor",
                       "levels_per_side": 5 if cfg.structural else 10,
                       "sizing": "flat" if cfg.structural else "doubling every two levels",
                       "exit": "4x ATR stack trail" if cfg.stop else "+2-step maker take-profit, no stop",
                       "day_end_flatten": True}
    return run


# ---------------------------------------------------------------------------
# Orchestration: run the configuration family per core engine
# ---------------------------------------------------------------------------

RECORDED_ORIGINAL: Mapping[str, Mapping[str, str]] = MappingProxyType({
    "strategies.funding_persistence": {"sharpe": "0.0805", "max_dd_pct": "18.17", "turnover_ann": "53.77"},
    "strategies.orthogonal_factors": {"sharpe": "0.3973", "max_dd_pct": "31.77", "turnover_ann": "26.77"},
    "strategies.carry_maker24": {"mean_saving_bp": "-0.189", "windows": "258"},
    "strategies.spot_perp_basis": {"sharpe": "0.3083", "max_dd_pct": "11.89", "turnover_ann": "59.65"},
    "strategies.xyz_clientele_tug": {"sharpe": "-0.7514", "max_dd_pct": "42.07", "turnover_ann": "26.57"},
    "strategies.l1_qp_optimizer": {"sharpe": "-1.6074", "max_dd_pct": "60.17", "turnover_ann": "19.52"},
    "strategies.carry_maker_bounded": {"mean_saving_bp": "-0.366", "windows": "336"},
    "strategies.funding_dispersion_carry": {"sharpe": "-0.0381", "max_dd_pct": "20.21", "turnover_ann": "31.55"},
    "strategies.low_turnover_blend": {"sharpe": "0.2150", "max_dd_pct": "10.14", "turnover_ann": "7.31"},
    "throne.strategies.breakout_strategy": {"trades": "10079", "win_rate_pct": "45.0", "net_r": "-0.136"},
    "throne.strategies.liquidity_sweep": {"trades": "8823", "win_rate_pct": "38.8", "net_r": "-0.179"},
    "throne.strategies.mean_reversion_strategy": {"trades": "59", "win_rate_pct": "25.4", "net_r": "-0.496"},
    "throne.strategies.momentum_strategy": {"trades": "6788", "win_rate_pct": "42.7", "net_r": "-0.001"},
    "throne.strategies.scalping_strategy": {"trades": "24702", "win_rate_pct": "51.5", "net_r": "-0.130"},
    "throne.strategies.sr_fibo_wrapper": {"trades": "17239", "win_rate_pct": "36.6", "net_r": "-0.316"},
    "throne.strategies.trend_continuation": {"trades": "7325", "win_rate_pct": "39.9", "net_r": "-0.201"},
    "strategies.hl_mm.policy": {"families_failed": "4 of 4"},
    "gold_sar.engine": {"best_binance_usdm_sharpe": "-5.5", "settings": "216"},
    "strategies.stopgrid": {"net_positive_runs": "314 of 7938"},
})

_APPLIED = "APPLIED"


def upgrade_matrix(spec: ArchivedSpec, alo_saving_bp: Decimal) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Plain-English (flag, how) lists of applied and not-applicable upgrades for an engine kind."""
    k = spec.engine_kind
    stock = spec.strategy_id == "strategies.xyz_clientele_tug"
    na: dict[str, str] = {}
    how: dict[str, str] = {}
    if k == KIND_BOOK:
        how = {
            UPG_STOP: "volatility-adaptive coin stop: a one-day adverse move above 4x ATR% flattens that coin for 7 days",
            UPG_REGIME: ("equal-weight stock index MA200 + vol-spike stress" if stock else "BTC MA200 + 10d/180d vol-spike stress proxy"),
            UPG_BOCPD: "BOCPD x conformal multiplier on the book's own shadow P&L",
            UPG_EXEC: ("HIP-3 Growth Mode: 10 -> 3 bp per side" if stock else
                       f"real-tape-anchored ALO saving credited: {_qs(alo_saving_bp)} bp per side"),
            UPG_CENTER: "10 % of turnover credited as internally crossed",
            UPG_TOXIC: "cascade days (4-sigma market or book shock) block every risk increase; reductions pass",
            UPG_STRUCT: spec.structural_fix,
        }
    elif k == KIND_EXEC:
        how = {UPG_STRUCT: spec.structural_fix, UPG_TOXIC: "VPIN (taker-buy volume) or 5-sigma cascade at arrival -> immediate taker; mid-window toxicity -> sweep",
               UPG_BOCPD: "changepoint probability > 0.5 at arrival -> immediate taker",
               UPG_REGIME: "stressed BTC regime halves the hard abort distance",
               UPG_EXEC: "HL post-only ALO with pessimistic trade-through fills and a 1 bp adverse-selection haircut"}
        na = {UPG_STOP: "an execution algorithm holds no position; its hard abort plays the stop role",
              UPG_CENTER: "a crossing credit would be assumed, not measured; execution verdicts use measured fills only"}
    elif k == KIND_DIR:
        how = {UPG_STOP: "max(4x ATR(14), the rule's own stop) initial stop and a trailing stop at the same ATR multiple",
               UPG_REGIME: "BTC MA200 + vol-spike stress (day D-1) scales each new trade",
               UPG_BOCPD: "hourly BOCPD x conformal multiplier scales each new trade",
               UPG_EXEC: "ALO entries and maker targets (trade-through fills, 1 bp AS haircut, missed fills skipped); stops stay takers",
               UPG_CENTER: "10 % cost credit for internal crossing",
               UPG_TOXIC: "no entry when VPIN is above its trailing 90th percentile or a 5-sigma cascade is live",
               UPG_STRUCT: spec.structural_fix}
    elif k == KIND_MM:
        how = {UPG_STRUCT: "vol-scaled quote edge (maker fee + AS haircut + 0.5 sigma) and VPIN side pulls",
               UPG_TOXIC: "5-sigma cascade -> reduce-only quoting",
               UPG_BOCPD: "changepoint probability > 0.5 doubles the quote edge; BOCPD x conformal scales size",
               UPG_REGIME: "BTC regime scales quote size"}
        na = {UPG_STOP: "the registered quoter is bounded by a 4-quote inventory cap; a stop would be a taker flatten it never had",
              UPG_EXEC: "a market maker is already 100 % maker; HL cancel-priority inside a block cannot be resolved from 5m bars",
              UPG_CENTER: "the quoter provides liquidity; internal crossing would net against its own flow"}
    elif k == KIND_GRID:
        how = {UPG_STRUCT: spec.structural_fix, UPG_STOP: "a 4x ATR trailing stop on the whole net stack replaces the +2-step take-profits",
               UPG_TOXIC: "no new ladder during VPIN toxicity or a cascade", UPG_BOCPD: "no new ladder while P(changepoint) > 0.5; size scaled",
               UPG_REGIME: "BTC regime scales ladder size", UPG_CENTER: "10 % cost credit for internal crossing"}
        na = {UPG_EXEC: "stop-entry ladders are takers by construction; a post-only ALO order cannot rest as a stop"}
    elif k == KIND_SAR:
        how = {UPG_STOP: "4x ATR(14) trailing stop-and-reverse (was 1.5x)", UPG_REGIME: "PAXG MA200 + vol-spike stress (day D-1) scales each segment",
               UPG_BOCPD: "hourly BOCPD x conformal multiplier scales each segment",
               UPG_EXEC: "venue fee only: HL PAXG core taker 4.5 bp vs Binance USD-M 5 bp; reversals stay takers (ALO impossible)",
               UPG_CENTER: "10 % cost credit for internal crossing", UPG_TOXIC: "segments that start in a cascade or VPIN toxicity stay flat",
               UPG_STRUCT: "London/NY session filter (07:00-20:00 UTC); segments starting outside it stay flat"}
    applied = [{"flag": f, "how": how[f]} for f in UPGRADE_FLAGS if f in how]
    not_app = [{"flag": f, "reason": na[f]} for f in UPGRADE_FLAGS if f in na]
    return applied, not_app


@dataclass
class _Shared:
    mkt: MarketData
    btc_mult: np.ndarray
    alo_saving_bp: Decimal = Decimal(0)
    alo_evidence: dict[str, str] = field(default_factory=dict)
    book_cache: dict[Any, Any] = field(default_factory=dict)
    sig_cache: dict[Any, Any] = field(default_factory=dict)
    ctx_cache: dict[Any, Any] = field(default_factory=dict)
    exec_bias: dict[str, float] = field(default_factory=dict)


def _ctx_for(spec: ArchivedSpec, sh: _Shared) -> IntradayContext:
    mkt = sh.mkt
    if spec.engine_kind == KIND_EXEC:
        panel, coins, ind = mkt.exec_5m, EXEC_COINS, False
    elif spec.engine_kind == KIND_DIR:
        panel, coins, ind = mkt.throne_15m, THRONE_COINS, True
    elif spec.engine_kind == KIND_MM:
        panel, coins, ind = mkt.exec_5m, MM_COINS, False
    elif spec.engine_kind == KIND_GRID:
        panel, coins, ind = mkt.throne_15m, GRID_COINS, True
    else:
        panel, coins, ind = mkt.gold_5m, ("PAXG",), True
    key = (panel.panel_id, coins, spec.dev_window if mkt.real_windows else None, ind)
    if key not in sh.ctx_cache:
        series = panel.get(coins)
        origin = panel.origin if panel.origin == mkt.btc_daily.origin else DATA_ORIGIN_MIXED
        sh.ctx_cache[key] = build_intraday_context(series, spec, mkt.real_windows, mkt.btc_daily.dates, sh.btc_mult, origin, ind)
    return sh.ctx_cache[key]


def _gold_regime(ctx: IntradayContext) -> tuple[np.ndarray, np.ndarray]:
    b = ctx.bars[0]
    day = b.t_ms // SECONDS_DAY_MS
    last = np.r_[day[1:] != day[:-1], True]
    mult, _, _ = daily_regime_multiplier(b.close[last])
    return day[last].astype("datetime64[D]"), mult


def run_engine_family(spec: ArchivedSpec, sh: _Shared) -> tuple[dict[str, EngineRun], dict[str, Any]]:
    """Every configuration of one core engine on identical data, plus its data-scope record."""
    k = spec.engine_kind
    mkt = sh.mkt
    runs: dict[str, EngineRun] = {}
    if k == KIND_BOOK:
        if spec.strategy_id == "strategies.xyz_clientele_tug":
            inp = prepare_stock_book(mkt.stocks, spec, mkt.real_windows)
            builder = _make_xyz_builder(mkt.stocks)
            panel_id, src = mkt.stocks.panel_id, mkt.stocks.source
        else:
            inp = prepare_crypto_book(mkt.crypto_daily, mkt.btc_daily, spec, mkt.real_windows,
                                      spec.strategy_id in HL_PNL_FUNDING_BOOKS)
            builder = BOOK_BUILDERS[spec.strategy_id]
            panel_id, src = mkt.crypto_daily.panel_id, mkt.crypto_daily.source
        for cfg in CONFIG_FAMILY:
            runs[cfg.config_id] = run_book_config(inp, builder, cfg, sh.alo_saving_bp, sh.book_cache)
        scope = {"panel": panel_id, "source": src, "bar": "1d", "symbols_loaded": len(inp.symbols),
                 "bar_count": int(inp.eval_end), "origin": inp.origin, "regime_source_origin": inp.regime_origin,
                 "regime_missing_days": inp.regime_missing_days, "universe": inp.universe_label,
                 "_inp": inp}
    else:
        ctx = _ctx_for(spec, sh)
        if k == KIND_EXEC:
            if spec.strategy_id not in sh.exec_bias:
                sh.exec_bias[spec.strategy_id] = exec_bias_bp(spec.strategy_id, ctx)
            for cfg in CONFIG_FAMILY:
                runs[cfg.config_id] = run_exec_config(spec.strategy_id, ctx, cfg, sh.exec_bias[spec.strategy_id])
        elif k == KIND_DIR:
            for cfg in CONFIG_FAMILY:
                runs[cfg.config_id] = run_throne_config(spec.strategy_id, ctx, cfg, sh.sig_cache)
        elif k == KIND_MM:
            for cfg in CONFIG_FAMILY:
                runs[cfg.config_id] = run_mm_config(ctx, cfg)
        elif k == KIND_GRID:
            for cfg in CONFIG_FAMILY:
                runs[cfg.config_id] = run_grid_config(ctx, cfg)
        else:
            greg = _gold_regime(ctx)
            for cfg in CONFIG_FAMILY:
                runs[cfg.config_id] = run_gold_sar_config(ctx, cfg, greg)
        bar_ms = ctx.bars[0].bar_ms
        scope = {"panel": {KIND_EXEC: "exec_5m", KIND_DIR: "throne_15m", KIND_MM: "exec_5m", KIND_GRID: "throne_15m",
                           KIND_SAR: "gold_5m"}[k],
                 "source": {KIND_SAR: sh.mkt.gold_5m.source}.get(k, sh.mkt.throne_15m.source),
                 "bar": f"{bar_ms // 60_000}m", "symbols_loaded": len(ctx.bars),
                 "bar_count": int(sum(b.n for b in ctx.bars)), "origin": ctx.origin,
                 "regime_missing_days": int(max(ov.regime_missing_days for ov in ctx.overlays.values())),
                 "vpin_method": ctx.overlays[ctx.bars[0].symbol].vpin_method,
                 "symbols": [b.symbol for b in ctx.bars]}
    lens = {r.net.shape[0] for r in runs.values()}
    if len(lens) != 1:
        raise ResurrectionLabError("MISALIGNED_CONFIGS", f"{spec.strategy_id}: configurations disagree on dates")
    first = runs[CFG_LEGACY.config_id]
    scope["start_utc"] = _iso_day(first.dates[0])
    scope["end_utc"] = _iso_day(first.dates[-1])
    scope["evaluation_window"] = (f"{spec.dev_window[0]}..{spec.dev_window[1]} (registered development window)"
                                  if (mkt.real_windows and spec.dev_window) else "full benchmark series")
    scope["locked_holdout"] = spec.locked_holdout
    scope["holdout_respected"] = True
    return runs, scope


# ---------------------------------------------------------------------------
# Causality proof (prefix_sha256 + leaky negative control), per core engine
# ---------------------------------------------------------------------------

_PROOF_SEED = 34_777
_PROOF_DAILY_ROWS = 520
_PROOF_BARS = 4_000
_PROOF_CUT = 0.70


def _shift_rows_up(a: np.ndarray | None) -> np.ndarray | None:
    """Leak: every row sees the next row's values (one-step lookahead)."""
    if a is None:
        return None
    out = np.empty_like(a)
    out[:-1] = a[1:]
    out[-1] = a[-1]
    return out


def _mutate_daily_panel(p: DailyPanel, cut: int, rng: np.random.Generator) -> DailyPanel:
    t, n = p.close.shape
    k = t - cut - 1
    walk = np.exp(np.cumsum(rng.normal(0.0, 0.05, (k, n)), axis=0))
    close = p.close.copy()
    close[cut + 1:] *= walk
    qvol = p.qvol.copy()
    qvol[cut + 1:] = qvol[cut + 1:][::-1] * rng.uniform(0.2, 5.0, (k, n))
    fund = p.funding.copy()
    fund[cut + 1:] = -fund[cut + 1:] + rng.normal(0.0, 2e-4, (k, n))
    spot = None if p.spot is None else p.spot.copy()
    if spot is not None:
        spot[cut + 1:] *= walk * np.exp(rng.normal(0.0, 0.01, (k, n)))
    hl = None if p.hl_funding is None else p.hl_funding.copy()
    if hl is not None:
        hl[cut + 1:] = hl[cut + 1:] + rng.normal(0.0, 3e-4, (k, n))
    return replace(p, close=close, qvol=qvol, funding=fund, spot=spot, hl_funding=hl)


def _leak_daily_panel(p: DailyPanel) -> DailyPanel:
    return replace(p, close=_shift_rows_up(p.close), qvol=_shift_rows_up(p.qvol), funding=_shift_rows_up(p.funding),
                   spot=_shift_rows_up(p.spot), hl_funding=_shift_rows_up(p.hl_funding))


def _rows_daily(p: DailyPanel, rows: int) -> DailyPanel:
    return replace(p, dates=p.dates[:rows], close=p.close[:rows], qvol=p.qvol[:rows], funding=p.funding[:rows],
                   spot=None if p.spot is None else p.spot[:rows],
                   hl_funding=None if p.hl_funding is None else p.hl_funding[:rows])


def _rows_stocks(p: StockPanel, rows: int) -> StockPanel:
    return replace(p, dates=p.dates[:rows], close=p.close[:rows], raw=p.raw[:rows], open=p.open[:rows], usd=p.usd[:rows])


def _mutate_stocks(p: StockPanel, cut: int, rng: np.random.Generator) -> StockPanel:
    t, n = p.close.shape
    k = t - cut - 1
    walk = np.exp(np.cumsum(rng.normal(0.0, 0.04, (k, n)), axis=0))
    out = {}
    for name in ("close", "raw", "open"):
        a = getattr(p, name).copy()
        a[cut + 1:] *= walk * np.exp(rng.normal(0.0, 0.01, (k, n)))
        out[name] = a
    usd = p.usd.copy()
    usd[cut + 1:] = usd[cut + 1:][::-1] * rng.uniform(0.2, 5.0, (k, n))
    return replace(p, usd=usd, **out)


def _leak_stocks(p: StockPanel) -> StockPanel:
    return replace(p, close=_shift_rows_up(p.close), raw=_shift_rows_up(p.raw), open=_shift_rows_up(p.open), usd=_shift_rows_up(p.usd))


def _mutate_daily_series(s: DailySeries, cut_day: np.datetime64, rng: np.random.Generator) -> DailySeries:
    m = s.dates > cut_day
    close = s.close.copy()
    k = int(m.sum())
    if k:
        close[m] *= np.exp(np.cumsum(rng.normal(0.0, 0.05, k)))
    return replace(s, close=close)


def _leak_daily_series(s: DailySeries) -> DailySeries:
    return replace(s, close=_shift_rows_up(s.close))


def _rows_bars(b: BarSeries, rows: int) -> BarSeries:
    return BarSeries(b.symbol, b.t_ms[:rows], b.bar_ms, b.open[:rows], b.high[:rows], b.low[:rows], b.close[:rows],
                     b.qvol[:rows], None if b.tbq is None else b.tbq[:rows])


def _mutate_bars(b: BarSeries, cut: int, rng: np.random.Generator) -> BarSeries:
    k = b.n - cut - 1
    f = np.exp(np.cumsum(rng.normal(0.0, 0.01, k)))
    o, h, lo, c = b.open.copy(), b.high.copy(), b.low.copy(), b.close.copy()
    o[cut + 1:] *= f
    c[cut + 1:] *= f * np.exp(rng.normal(0.0, 0.004, k))
    h[cut + 1:] = np.maximum.reduce([h[cut + 1:] * f, o[cut + 1:], c[cut + 1:]]) * np.exp(np.abs(rng.normal(0.0, 0.002, k)))
    lo[cut + 1:] = np.minimum.reduce([lo[cut + 1:] * f, o[cut + 1:], c[cut + 1:]]) * np.exp(-np.abs(rng.normal(0.0, 0.002, k)))
    qv = b.qvol.copy()
    qv[cut + 1:] = qv[cut + 1:][::-1] * rng.uniform(0.2, 5.0, k)
    tb = None
    if b.tbq is not None:
        tb = qv * rng.uniform(0.02, 0.98, b.n)
        tb[: cut + 1] = b.tbq[: cut + 1]
    return BarSeries(b.symbol, b.t_ms, b.bar_ms, o, h, lo, c, qv, tb)


def _leak_bars(b: BarSeries) -> BarSeries:
    return BarSeries(b.symbol, b.t_ms, b.bar_ms, _shift_rows_up(b.open), _shift_rows_up(b.high), _shift_rows_up(b.low),
                     _shift_rows_up(b.close), _shift_rows_up(b.qvol), _shift_rows_up(b.tbq))


def _book_proof_path(spec: ArchivedSpec, crypto: DailyPanel, stocks: StockPanel, btc: DailySeries, alo: Decimal) -> tuple[np.ndarray, int]:
    if spec.strategy_id == "strategies.xyz_clientele_tug":
        inp = prepare_stock_book(stocks, spec, False)
        builder = _make_xyz_builder(stocks)
    else:
        inp = prepare_crypto_book(crypto, btc, spec, False, spec.strategy_id in HL_PNL_FUNDING_BOOKS)
        builder = BOOK_BUILDERS[spec.strategy_id]
    run = run_book_config(inp, builder, CFG_UPGRADED, alo, {})
    w = np.asarray(run.decision_path)
    return np.column_stack([w, inp.regime[:, None]]), w.shape[0]


def _intraday_proof_path(spec: ArchivedSpec, series: Sequence[BarSeries], btc: DailySeries,
                         alo: Decimal) -> tuple[np.ndarray, np.ndarray | None]:
    """(coins x bars x features decision/overlay path, execution action log or None)."""
    mult, _, _ = daily_regime_multiplier(btc.close)
    k = spec.engine_kind
    ctx = build_intraday_context(series, spec, False, btc.dates, mult, DATA_ORIGIN_SYNTH, k != KIND_EXEC and k != KIND_MM)
    m = ctx.bars[0].n
    acts = None
    if k == KIND_EXEC:
        run = run_exec_config(spec.strategy_id, ctx, CFG_UPGRADED, 0.0)
        acts = np.asarray(run.decision_path)
        expo = np.zeros((len(ctx.bars), m))
    else:
        if k == KIND_DIR:
            run = run_throne_config(spec.strategy_id, ctx, CFG_UPGRADED, {})
        elif k == KIND_MM:
            run = run_mm_config(ctx, CFG_UPGRADED)
        elif k == KIND_GRID:
            run = run_grid_config(ctx, CFG_UPGRADED)
        else:
            run = run_gold_sar_config(ctx, CFG_UPGRADED, _gold_regime(ctx))
        expo = np.asarray(run.decision_path).reshape(len(ctx.bars), m)
    feats = []
    for i, b in enumerate(ctx.bars):
        ov = ctx.overlays[b.symbol]
        feats.append(np.column_stack([expo[i], ov.sizing, ov.cp_prob, ov.regime, ov.vpin, ov.atr,
                                      ov.toxic.astype(np.float64), ov.cascade.astype(np.float64)]))
    return np.stack(feats), acts


def _prefix_hash(path: Any, cut: int, kind: str) -> str:
    if kind == KIND_BOOK:
        return _array_sha256(path[: cut + 1])
    feats, acts = path
    h = hashlib.sha256(_array_sha256(feats[:, : cut + 1, :]).encode("ascii"))
    if acts is not None:
        sel = acts[acts[:, 1] <= cut] if acts.size else acts
        h.update(_array_sha256(sel).encode("ascii"))
    return h.hexdigest()


def _full_hash(path: Any, kind: str) -> str:
    if kind == KIND_BOOK:
        return _array_sha256(path)
    feats, acts = path
    return hashlib.sha256((_array_sha256(feats) + ("" if acts is None else _array_sha256(acts))).encode("ascii")).hexdigest()


def prove_engine_causality(spec: ArchivedSpec, mkt: MarketData, alo: Decimal = Decimal(0)) -> dict[str, Any]:
    """prefix_sha256 must survive mutation of every bar after t_cut; a one-step leak must break it."""
    rng = np.random.default_rng(_PROOF_SEED)
    k = spec.engine_kind
    if k == KIND_BOOK:
        stock = spec.strategy_id == "strategies.xyz_clientele_tug"
        if stock:
            rows = min(_PROOF_DAILY_ROWS, mkt.stocks.dates.shape[0])
            base_s = _rows_stocks(mkt.stocks, rows)
            cut = int(rows * _PROOF_CUT)
            mut_s = _mutate_stocks(base_s, cut, rng)
            base_c = mut_c = mkt.crypto_daily
            btc_b = btc_m = mkt.btc_daily
            leak_pair = ((mkt.crypto_daily, _leak_stocks(base_s), mkt.btc_daily), (mkt.crypto_daily, _leak_stocks(mut_s), mkt.btc_daily))
            pair = ((base_c, base_s, btc_b), (mut_c, mut_s, btc_m))
        else:
            rows = min(_PROOF_DAILY_ROWS, mkt.crypto_daily.dates.shape[0])
            base_c = _rows_daily(mkt.crypto_daily, rows)
            cut = int(rows * _PROOF_CUT)
            mut_c = _mutate_daily_panel(base_c, cut, rng)
            cut_day = base_c.dates[cut]
            btc_m = _mutate_daily_series(mkt.btc_daily, cut_day, rng)
            pair = ((base_c, mkt.stocks, mkt.btc_daily), (mut_c, mkt.stocks, btc_m))
            leak_pair = ((_leak_daily_panel(base_c), mkt.stocks, _leak_daily_series(mkt.btc_daily)),
                         (_leak_daily_panel(mut_c), mkt.stocks, _leak_daily_series(btc_m)))
        p0, _ = _book_proof_path(spec, pair[0][0], pair[0][1], pair[0][2], alo)
        p1, _ = _book_proof_path(spec, pair[1][0], pair[1][1], pair[1][2], alo)
        l0, _ = _book_proof_path(spec, leak_pair[0][0], leak_pair[0][1], leak_pair[0][2], alo)
        l1, _ = _book_proof_path(spec, leak_pair[1][0], leak_pair[1][1], leak_pair[1][2], alo)
        unit = "daily rows"
    else:
        panel = {KIND_EXEC: mkt.exec_5m, KIND_DIR: mkt.throne_15m, KIND_MM: mkt.exec_5m, KIND_GRID: mkt.throne_15m,
                 KIND_SAR: mkt.gold_5m}[k]
        coins = {KIND_EXEC: EXEC_COINS[:3], KIND_DIR: THRONE_COINS, KIND_MM: MM_COINS, KIND_GRID: GRID_COINS,
                 KIND_SAR: ("PAXG",)}[k]
        series = [s for s in panel.get(coins)][:3]
        rows = min(_PROOF_BARS, min(s.n for s in series))
        base = [_rows_bars(s, rows) for s in series]
        cut = int(rows * _PROOF_CUT)
        mut = [_mutate_bars(s, cut, rng) for s in base]
        cut_day = np.datetime64(int(base[0].t_ms[cut] // SECONDS_DAY_MS), "D")
        btc_m = _mutate_daily_series(mkt.btc_daily, cut_day, rng)
        p0 = _intraday_proof_path(spec, base, mkt.btc_daily, alo)
        p1 = _intraday_proof_path(spec, mut, btc_m, alo)
        l0 = _intraday_proof_path(spec, [_leak_bars(s) for s in base], _leak_daily_series(mkt.btc_daily), alo)
        l1 = _intraday_proof_path(spec, [_leak_bars(s) for s in mut], _leak_daily_series(btc_m), alo)
        unit = f"{base[0].bar_ms // 60_000}m bars"
    h0, h1 = _prefix_hash(p0, cut, k), _prefix_hash(p1, cut, k)
    n0, n1 = _prefix_hash(l0, cut, k), _prefix_hash(l1, cut, k)
    full_changed = _full_hash(p0, k) != _full_hash(p1, k)
    ok = (h0 == h1) and (n0 != n1) and full_changed
    return {
        "strategy_id": spec.strategy_id, "unit": unit, "rows": int(rows), "t_cut_index": int(cut),
        "prefix_sha256_original": h0, "prefix_sha256_mutated": h1, "prefix_identical": h0 == h1,
        "suffix_changed": bool(full_changed),
        "negative_control": "one-step lookahead leak (every bar sees the next bar)",
        "negative_control_sha256_original": n0, "negative_control_sha256_mutated": n1,
        "negative_control_detected": n0 != n1, "causal_proof_ok": bool(ok),
    }


# ---------------------------------------------------------------------------
# Verdicts and plain-English diagnosis
# ---------------------------------------------------------------------------


def _d(s: str) -> Decimal:
    return Decimal(s)


def dsr_required_sharpe(n_days: int, expected_max_sharpe_ann: str, ppy: int, target_dsr: float = 0.80) -> str:
    """Annual Sharpe needed for DSR >= target at this sample length and trial count (normal-moment approximation)."""
    if n_days < 3:
        return _qs(0)
    z = 0.8416212335729143 if target_dsr == 0.80 else 0.0
    sr0 = float(expected_max_sharpe_ann) / math.sqrt(ppy)
    return _qs((sr0 + z / math.sqrt(n_days - 1)) * math.sqrt(ppy))


def decide_verdict(after: Mapping[str, Any], deltas: Mapping[str, str], dsr: str, pbo: str, causal_ok: bool,
                   exec_bar: Mapping[str, bool] | None = None) -> tuple[str, list[str], list[str]]:
    """Apply the fixed verdict bars. Returns (verdict, failed PASS criteria, failed BORDERLINE criteria)."""
    so, sf, dd = _d(after["sharpe_oos"]), _d(after["sharpe_full"]), _d(after["max_dd_pct"])
    dso = _d(deltas["sharpe_delta_oos"])
    checks_pass = [
        ("sharpe_oos >= 0.75", so >= BAR_PASS_SHARPE_OOS, after["sharpe_oos"]),
        ("sharpe_full >= 0.65", sf >= BAR_PASS_SHARPE_FULL, after["sharpe_full"]),
        ("dsr >= 0.80", _d(dsr) >= BAR_PASS_DSR, dsr),
        ("pbo <= 0.35", _d(pbo) <= BAR_PASS_PBO, pbo),
        ("max_dd_pct <= 25", dd <= BAR_PASS_MAX_DD_PCT, after["max_dd_pct"]),
        ("trade_count >= 25", int(after["trade_count"]) >= BAR_PASS_MIN_TRADES, str(after["trade_count"])),
        ("causal_proof_ok", causal_ok, str(causal_ok)),
        ("sharpe_delta_oos > 0.25", dso > BAR_MIN_SHARPE_DELTA_OOS, deltas["sharpe_delta_oos"]),
    ]
    checks_border = [
        ("sharpe_oos >= 0.35", so >= BAR_BORDER_SHARPE_OOS, after["sharpe_oos"]),
        ("sharpe_delta_oos > 0.25", dso > BAR_MIN_SHARPE_DELTA_OOS, deltas["sharpe_delta_oos"]),
        ("causal_proof_ok", causal_ok, str(causal_ok)),
    ]
    if exec_bar is not None:
        checks_pass += [("registered real-tape bar: mean saving > 1.5 bp, t >= 2, both sides > 0",
                         exec_bar["pass"], str(exec_bar["pass"]))]
        checks_border += [("execution saving > 0 bp with window t >= 2", exec_bar["border"], str(exec_bar["border"]))]
    fail_p = [f"{name} (got {val})" for name, ok, val in checks_pass if not ok]
    fail_b = [f"{name} (got {val})" for name, ok, val in checks_border if not ok]
    if not fail_p:
        return VERDICT_PASS, fail_p, fail_b
    if not fail_b:
        return VERDICT_BORDERLINE, fail_p, fail_b
    return VERDICT_FAILED, fail_p, fail_b


def _why(spec: ArchivedSpec, before: Mapping[str, Any], after: Mapping[str, Any], deltas: Mapping[str, str],
         after_diag: Mapping[str, Any] | None = None) -> str:
    if spec.engine_kind == KIND_EXEC and after_diag is not None:
        return (f"the gated algorithm's real-tape-anchored mean saving is {after_diag['mean_saving_bp_anchored']} bp per window "
                f"(window t {after_diag['window_t_stat']}, median {after_diag['median_saving_bp_anchored']} bp, CVaR-5 % "
                f"{after_diag['cvar5_saving_bp_anchored']} bp). It sent {after_diag['gated_to_taker_pct']} % of windows straight to "
                "taker, but the adverse-selection tail still outweighs the median saving, so it does not beat an immediate "
                "taker by the registered 1.5 bp")
    gross_after = float(after["ann_return_pct"]) + float(after["cost_drag_bps_yr"]) / 100.0
    reasons = []
    if gross_after <= 0:
        reasons.append(f"the signal has no gross edge left once upgraded ({_qs(gross_after)} %/yr before costs)")
    elif float(after["ann_return_pct"]) < 0:
        reasons.append(f"costs ({after['cost_drag_bps_yr']} bp/yr) still exceed the gross edge ({_qs(gross_after)} %/yr before costs)")
    if float(after["sharpe_is"]) > 0.3 and float(after["sharpe_oos"]) < 0:
        reasons.append("the in-sample edge does not persist out of sample")
    if float(deltas["sharpe_delta_oos"]) <= 0:
        reasons.append("the upgrade stack did not raise out-of-sample Sharpe")
    if float(after["max_dd_pct"]) > 25:
        reasons.append(f"drawdown {after['max_dd_pct']} % stays above the 25 % bar")
    return "; ".join(reasons) if reasons else "the edge improved but not enough to clear every bar"


def plain_english(spec: ArchivedSpec, before: Mapping[str, Any], after: Mapping[str, Any], deltas: Mapping[str, str],
                  verdict: str, fail_p: Sequence[str], dsr_need: str, n_trials: int, fidelity: str,
                  after_diag: Mapping[str, Any] | None = None) -> str:
    s = (f"BEFORE (legacy replica): Sharpe {before['sharpe_full']} full / {before['sharpe_oos']} OOS, max DD {before['max_dd_pct']} %, "
         f"cost drag {before['cost_drag_bps_yr']} bp/yr. AFTER (full Wave 26-34 stack): Sharpe {after['sharpe_full']} full / "
         f"{after['sharpe_oos']} OOS (OOS change {deltas['sharpe_delta_oos']}), max DD {after['max_dd_pct']} %, cost drag "
         f"{after['cost_drag_bps_yr']} bp/yr (saves {deltas['cost_savings_bps_yr']} bp/yr). ")
    if verdict == VERDICT_PASS:
        s += "Every bar clears. Treat it as a lead for a fresh registration and its sealed holdout, not as capital. "
    elif verdict == VERDICT_BORDERLINE:
        s += ("Worth a paper shadow: out-of-sample Sharpe and the improvement clear the borderline bar, but "
              f"{len(fail_p)} PASS criteria fail, including DSR (it needs about {dsr_need} annual Sharpe at {n_trials} trials). ")
    else:
        s += f"Still dead: {_why(spec, before, after, deltas, after_diag)}. "
    return s + fidelity


def replica_gap(spec: ArchivedSpec, before: Mapping[str, Any]) -> bool:
    """True when the legacy replica is materially unlike the recorded study (row is then about the replica)."""
    rec = RECORDED_ORIGINAL.get(spec.strategy_id, {})
    if "sharpe" in rec:
        return abs(float(before["sharpe_full"]) - float(rec["sharpe"])) > 0.5
    if "trades" in rec:
        ratio = int(before["trade_count"]) / max(1, int(rec["trades"]))
        return not (0.4 <= ratio <= 2.5)
    return False


def _fidelity(spec: ArchivedSpec, before: Mapping[str, Any], legacy: EngineRun) -> str:
    rec = RECORDED_ORIGINAL.get(spec.strategy_id, {})
    gap = (" REPLICA GAP: the replica is materially unlike the recorded study, so this row is evidence about the replica "
           "on the data on disk, not about the original engine.") if replica_gap(spec, before) else ""
    if "sharpe" in rec:
        return (f"Replica fidelity: legacy replica Sharpe {before['sharpe_full']} vs recorded {rec['sharpe']}; turnover "
                f"{before['turnover_ann']}x vs {rec['turnover_ann']}x/yr.{gap}")
    if "trades" in rec:
        return (f"Replica fidelity: legacy replica {before['trade_count']} trades, win {before['win_rate_pct']} % vs recorded "
                f"{rec['trades']} trades, win {rec['win_rate_pct']} % (net {rec['net_r']} R).{gap}")
    if "mean_saving_bp" in rec:
        return (f"Replica fidelity: the bar simulation is anchored to the recorded real-tape mean ({rec['mean_saving_bp']} bp) "
                f"by construction; raw bar-simulation bias removed: {legacy.diagnostics.get('real_tape_bias_removed_bp')} bp.")
    return "Replica fidelity: the recorded study has no directly comparable single number."


def _exec_bar_from_diag(dg: Mapping[str, Any]) -> dict[str, bool]:
    """Registered real-tape bar of HL_EDGE 145/149 on the anchored per-window savings."""
    mean, t = Decimal(dg["mean_saving_bp_anchored"]), Decimal(dg["window_t_stat"])
    both = Decimal(dg["buy_mean_bp"]) > 0 and Decimal(dg["sell_mean_bp"]) > 0
    return {"pass": mean > Decimal("1.5") and t >= 2 and both, "border": mean > 0 and t >= 2}


def _exec_bar(run: EngineRun) -> dict[str, bool]:
    return _exec_bar_from_diag(run.diagnostics)


def _exec_bar_from_row(row: Mapping[str, Any]) -> dict[str, bool]:
    return _exec_bar_from_diag(row["diagnostics"]["after"])


def robustness_checks(run: EngineRun, late_run: EngineRun | None) -> dict[str, Any]:
    """Diagnostics (never gates): double cost, best-quarter concentration, OOS without it, one-day-late (books)."""
    net = np.asarray(run.net, dtype=np.float64)
    n = net.shape[0]
    _, oos0 = _split_points(n)
    dbl = net - run.cost
    years = run.dates.astype("datetime64[Y]").astype(np.int64) + 1970
    months = run.dates.astype("datetime64[M]").astype(np.int64) % 12
    qi = years * 4 + months // 3
    uq = np.unique(qi)
    sums = np.array([float(net[qi == q].sum()) for q in uq])
    b = int(np.argmax(sums))
    best_q = int(uq[b])
    total = float(net.sum())
    ex = (np.arange(n) >= oos0) & (qi != best_q)
    out: dict[str, Any] = {
        "double_cost_sharpe_full": _qs(_sharpe(dbl, run.ppy)),
        "double_cost_sharpe_oos": _qs(_sharpe(dbl[oos0:], run.ppy)),
        "best_quarter": f"{best_q // 4}-Q{best_q % 4 + 1}",
        "best_quarter_return_sum_pct": _qs(sums[b] * 100.0),
        "total_return_sum_pct": _qs(total * 100.0),
        "best_quarter_share_pct": _qs(sums[b] / total * 100.0) if total > 1e-12 else "not_meaningful_total_not_positive",
        "sharpe_oos_ex_best_quarter": _qs(_sharpe(net[ex], run.ppy)),
    }
    if late_run is not None:
        out["one_day_late_sharpe_full"] = _qs(_sharpe(late_run.net, late_run.ppy))
        _, lo0 = _split_points(late_run.net.shape[0])
        out["one_day_late_sharpe_oos"] = _qs(_sharpe(late_run.net[lo0:], late_run.ppy))
    else:
        out["one_day_late_sharpe_full"] = "not_applicable_bar_simulated_fills"
        out["one_day_late_sharpe_oos"] = "not_applicable_bar_simulated_fills"
    return out


def _deltas(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, str]:
    with localcontext(_CTX):
        bdd, add = _d(before["max_dd_pct"]), _d(after["max_dd_pct"])
        ddr = ((bdd - add) / bdd * 100) if bdd > 0 else Decimal(0)
        return {
            "sharpe_delta_full": _qs(_d(after["sharpe_full"]) - _d(before["sharpe_full"])),
            "sharpe_delta_oos": _qs(_d(after["sharpe_oos"]) - _d(before["sharpe_oos"])),
            "dd_reduction_pct": _qs(ddr),
            "cost_savings_bps_yr": _qs(_d(before["cost_drag_bps_yr"]) - _d(after["cost_drag_bps_yr"])),
        }


def evaluate_core(spec: ArchivedSpec, sh: _Shared) -> tuple[dict[str, Any], dict[str, EngineRun], dict[str, Any]]:
    runs, scope = run_engine_family(spec, sh)
    legacy, upgraded = runs[CFG_LEGACY.config_id], runs[CFG_UPGRADED.config_id]
    before, after = compute_metrics(legacy), compute_metrics(upgraded)
    deltas = _deltas(before, after)
    dsr_b = compute_dsr(legacy.net, REGISTRY_TRIALS, legacy.ppy)
    dsr_a = compute_dsr(upgraded.net, N_TRIALS_EFFECTIVE, upgraded.ppy)
    pbo = compute_pbo([runs[c].net for c in CONFIG_IDS], upgraded.ppy)
    proof = prove_engine_causality(spec, sh.mkt, sh.alo_saving_bp)
    exec_bar = _exec_bar(upgraded) if spec.engine_kind == KIND_EXEC else None
    verdict, fail_p, fail_b = decide_verdict(after, deltas, dsr_a["dsr"], pbo["pbo"], proof["causal_proof_ok"], exec_bar)
    need = dsr_required_sharpe(after["n_days"], dsr_a["expected_max_sharpe_ann"], upgraded.ppy)
    late = None
    if spec.engine_kind == KIND_BOOK:
        inp = scope["_inp"]
        w = np.asarray(upgraded.decision_path)
        large, small, _ = _book_costs(CFG_UPGRADED, inp.ppy == 252, sh.alo_saving_bp)
        late = _simulate_book(np.vstack([np.zeros((1, w.shape[1])), w[:-1]]), inp, large, small)
    robust = robustness_checks(upgraded, late)
    applied, not_app = upgrade_matrix(spec, sh.alo_saving_bp)
    row = CURATED_CATALOG[spec.catalog_key]
    fidelity = _fidelity(spec, before, legacy)
    high_sharpe = float(after["sharpe_full"]) > 3.0
    data_scope = {k: v for k, v in scope.items() if not k.startswith("_")}
    result = {
        "strategy_id": spec.strategy_id, "module_path": spec.module_path, "display_name": row.human_name,
        "cohort": spec.cohort, "evaluation_role": spec.role, "engine_kind": spec.engine_kind,
        "registry_ref": spec.registry_ref, "registry_status": STATUS_CLOSED, "linked_core_engine": None,
        "data_origin": scope["origin"], "data_scope": data_scope,
        "original_failure_reason": f"{row.closed_reason} {spec.recorded_failure}",
        "recorded_original": dict(RECORDED_ORIGINAL.get(spec.strategy_id, {})),
        "legacy_rules": spec.legacy_rules, "upgraded_rules": spec.upgraded_rules, "structural_fix": spec.structural_fix,
        "upgrades_applied": applied, "upgrades_not_applicable": not_app,
        "before": before, "after": after, "deltas": deltas,
        "dsr": {"before": dsr_b, "after": dsr_a, "n_trials_before": REGISTRY_TRIALS, "n_trials_effective": N_TRIALS_EFFECTIVE,
                "basis": "full-window daily net returns", "sharpe_needed_for_dsr_0_80": need},
        "pbo": pbo,
        "causal_proof_ok": proof["causal_proof_ok"],
        "verdict": verdict, "failed_pass_criteria": fail_p, "failed_borderline_criteria": fail_b,
        "high_sharpe_flag": high_sharpe,
        "plain_english_diagnosis": plain_english(spec, before, after, deltas, verdict, fail_p, need, N_TRIALS_EFFECTIVE, fidelity,
                                                 upgraded.diagnostics)
        + (" Sharpe above 3 is treated as a bug until a sealed holdout or real tape confirms it." if high_sharpe else "")
        + (f" Concentration check: {robust['best_quarter']} contributed {robust['best_quarter_return_sum_pct']} of "
           f"{robust['total_return_sum_pct']} summed %; without that quarter the OOS Sharpe is "
           f"{robust['sharpe_oos_ex_best_quarter']}. Double cost: {robust['double_cost_sharpe_full']} full / "
           f"{robust['double_cost_sharpe_oos']} OOS; one day late: {robust['one_day_late_sharpe_full']} full / "
           f"{robust['one_day_late_sharpe_oos']} OOS." if verdict in (VERDICT_PASS, VERDICT_BORDERLINE) else ""),
        "robustness": robust,
        "replica_fidelity": fidelity,
        "replica_gap_flag": replica_gap(spec, before),
        "equity_curve_summary": {"before": equity_curve_summary(legacy), "after": equity_curve_summary(upgraded)},
        "diagnostics": {"before": _viewer_diag(legacy.diagnostics), "after": _viewer_diag(upgraded.diagnostics)},
    }
    fam = {c: compute_metrics(runs[c])["sharpe_oos"] for c in CONFIG_IDS}
    result["config_family_sharpe_oos"] = fam
    with localcontext(_CTX):
        result["upgrade_marginal_sharpe_oos"] = {
            c.replace("ablate_", ""): _qs(_d(fam[CFG_UPGRADED.config_id]) - _d(fam[c])) for c in CONFIG_IDS if c.startswith("ablate_")}
    return result, runs, {"proof": proof, "scope": scope}


def _viewer_diag(d: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, bool) or isinstance(v, int) or isinstance(v, str):
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [str(x) for x in v]
        elif isinstance(v, Decimal):
            out[k] = _qs(v)
        else:
            out[k] = _qs(v)
    return out


def companion_row(spec: ArchivedSpec, core: Mapping[str, Any]) -> dict[str, Any]:
    row = CURATED_CATALOG[spec.catalog_key]
    return {
        "strategy_id": spec.strategy_id, "module_path": spec.module_path, "display_name": row.human_name,
        "cohort": spec.cohort, "evaluation_role": spec.role, "engine_kind": KIND_COMPANION,
        "registry_ref": spec.registry_ref, "registry_status": STATUS_CLOSED, "linked_core_engine": spec.linked_core,
        "data_origin": core["data_origin"], "data_scope": None,
        "original_failure_reason": f"{row.closed_reason} {spec.recorded_failure}",
        "legacy_rules": spec.legacy_rules, "upgraded_rules": spec.upgraded_rules, "structural_fix": spec.structural_fix,
        "upgrades_applied": [], "upgrades_not_applicable": [{"flag": f, "reason": "harness twin: it trades nothing itself"} for f in UPGRADE_FLAGS],
        "before": None, "after": None, "deltas": None, "dsr": None, "pbo": None,
        "causal_proof_ok": core["causal_proof_ok"],
        "verdict": VERDICT_COMPANION, "linked_core_verdict": core["verdict"],
        "failed_pass_criteria": [], "failed_borderline_criteria": [],
        "plain_english_diagnosis": (f"Harness twin of {spec.linked_core}: it trades nothing of its own, so it is not re-simulated "
                                    f"or counted. It inherits the engine verdict {core['verdict']}."),
        "equity_curve_summary": None,
    }


# ---------------------------------------------------------------------------
# Combined A/B of anything that resurrected or is borderline
# ---------------------------------------------------------------------------


def portfolio_ab(results: Sequence[Mapping[str, Any]], all_runs: Mapping[str, Mapping[str, EngineRun]]) -> dict[str, Any]:
    members = [r["strategy_id"] for r in results if r["verdict"] in (VERDICT_PASS, VERDICT_BORDERLINE)]
    if not members:
        return {"eligible_count": 0, "members": [],
                "note": "No core engine reached RESURRECTED_PASS or PROMISING_BORDERLINE_SHADOW, so there is no combined book."}

    def _combine(cfg_id: str) -> EngineRun:
        series = [all_runs[m][cfg_id] for m in members]
        d_lo = min(s.dates[0] for s in series)
        d_hi = max(s.dates[-1] for s in series)
        dates = np.arange(d_lo, d_hi + 1, dtype="datetime64[D]")
        net = np.zeros(dates.shape[0])
        cost = np.zeros(dates.shape[0])
        turn = np.zeros(dates.shape[0])
        total = Decimal(0)
        weights = []
        for s in series:
            is_end, _ = _split_points(s.net.shape[0])
            sd = float(np.std(s.net[:is_end], ddof=1)) if is_end > 2 else 0.0
            weights.append(1.0 / sd if sd > 1e-12 else 0.0)
        wsum = sum(weights) or 1.0
        for s, w in zip(series, weights):
            wn = w / wsum
            idx = (s.dates - d_lo).astype(np.int64)
            net[idx] += wn * s.net
            cost[idx] += wn * s.cost
            turn[idx] += wn * s.turnover
            with localcontext(_CTX):
                total += _dec(round(wn, 12)) * s.cost_total
        return EngineRun(dates, net, cost, total, turn, net.copy(), sum(s.trade_count for s in series), 365, "daily_net")

    b, a = _combine(CFG_LEGACY.config_id), _combine(CFG_UPGRADED.config_id)
    mb, ma = compute_metrics(b), compute_metrics(a)
    return {
        "eligible_count": len(members), "members": members, "weighting": "inverse in-sample volatility of each member",
        "before": mb, "after": ma, "deltas": _deltas(mb, ma),
        "dsr_after": compute_dsr(a.net, N_TRIALS_EFFECTIVE, 365),
        "equity_curve_summary": {"before": equity_curve_summary(b), "after": equity_curve_summary(a)},
        "center_book_crossing_measured": None if len(members) < 2 else "members trade different instruments or clocks; not netted",
    }


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = ("http://", "https://", ":\\", "\\Users", "/Users/", "/home/", "C:/", "c:/")


def find_viewer_safety_violations(obj: Any, path: str = "$") -> list[str]:
    out: list[str] = []
    if isinstance(obj, float):
        out.append(f"{path}: float")
    elif isinstance(obj, str):
        for bad in _FORBIDDEN_SUBSTRINGS:
            if bad in obj:
                out.append(f"{path}: contains {bad!r}")
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                out.append(f"{path}: non-string key")
            out.extend(find_viewer_safety_violations(v, f"{path}.{k}"))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out.extend(find_viewer_safety_violations(v, f"{path}[{i}]"))
    elif obj is None or isinstance(obj, (bool, int)):
        pass
    else:
        out.append(f"{path}: unsupported type {type(obj).__name__}")
    return out


def _coverage(mkt: MarketData) -> list[dict[str, Any]]:
    rows = []
    cd = mkt.crypto_daily
    rows.append({"panel": cd.panel_id, "data_origin": cd.origin, "source": cd.source, "symbols_loaded": len(cd.symbols),
                 "bar": "1d", "bar_count": int(cd.dates.shape[0]), "start_utc": _iso_day(cd.dates[0]), "end_utc": _iso_day(cd.dates[-1]),
                 "spot_loaded": cd.spot is not None, "hl_funding_loaded": cd.hl_funding is not None, "fallback_reason": cd.fallback_reason})
    st = mkt.stocks
    rows.append({"panel": st.panel_id, "data_origin": st.origin, "source": st.source, "symbols_loaded": len(st.symbols), "bar": "1d",
                 "bar_count": int(st.dates.shape[0]), "start_utc": _iso_day(st.dates[0]), "end_utc": _iso_day(st.dates[-1]),
                 "fallback_reason": st.fallback_reason})
    for p in (mkt.throne_15m, mkt.exec_5m, mkt.gold_5m):
        rows.append({"panel": p.panel_id, "data_origin": p.origin, "source": p.source, "symbols_loaded": len(p.series),
                     "symbols": [s.symbol for s in p.series], "bar": f"{p.bar_ms // 60_000}m",
                     "bar_count": int(sum(s.n for s in p.series)),
                     "start_utc": _iso_ms(min(int(s.t_ms[0]) for s in p.series)),
                     "end_utc": _iso_ms(max(int(s.t_ms[-1]) for s in p.series) + p.bar_ms - 1),
                     "taker_buy_volume": all(s.tbq is not None for s in p.series), "fallback_reason": p.fallback_reason})
    bd = mkt.btc_daily
    rows.append({"panel": bd.series_id, "data_origin": bd.origin, "source": bd.source, "symbols_loaded": 1, "bar": "1d",
                 "bar_count": int(bd.dates.shape[0]), "start_utc": _iso_day(bd.dates[0]), "end_utc": _iso_day(bd.dates[-1]),
                 "fallback_reason": ""})
    return rows


def _overall_origin(coverage: Sequence[Mapping[str, Any]]) -> str:
    origins = {r["data_origin"] for r in coverage}
    if origins == {DATA_ORIGIN_REAL}:
        return DATA_ORIGIN_REAL
    if origins == {DATA_ORIGIN_SYNTH}:
        return DATA_ORIGIN_SYNTH
    return DATA_ORIGIN_MIXED


def _cost_model_record(sh: _Shared) -> dict[str, Any]:
    return {
        "hl_core_taker_bp": _qs(HL_CORE_TAKER_BP), "hl_core_maker_bp": _qs(HL_CORE_MAKER_BP),
        "binance_usdm_taker_bp": _qs(BINANCE_USDM_TAKER_BP), "slippage_large_bp": _qs(SLIP_LARGE_BP),
        "slippage_small_bp": _qs(SLIP_SMALL_BP), "throne_round_trip_bp": _qs(THRONE_SIDE_BP * 2),
        "xyz_standard_side_bp": _qs(XYZ_STANDARD_SIDE_BP), "xyz_growth_side_bp": _qs(XYZ_GROWTH_SIDE_BP),
        "hip3_growth_taker_bp": _qs(HL_HIP3_GROWTH_TAKER_BP), "hip3_standard_taker_bp": _qs(HL_HIP3_STANDARD_TAKER_BP),
        "xyz_gold_growth_mode": False,
        "maker_adverse_selection_haircut_bp": _qs(MAKER_AS_HAIRCUT_BP), "trade_through_bp": _qs(TRADE_THROUGH_BP),
        "half_spread_large_bp": _qs(HALF_SPREAD_LARGE_BP), "half_spread_small_bp": _qs(HALF_SPREAD_SMALL_BP),
        "delist_penalty_bp": _qs(DELIST_PENALTY_BP),
        "center_book_standalone_cross_fraction": _qs(CENTER_BOOK_STANDALONE_CROSS_FRACTION),
        "center_book_note": ("10 % sits below the smallest cross-sleeve netting cut measured in the repo (13.29 %, HL_EDGE 151). "
                             "No repo study reproduces a -67.35 % fee-spread cut, so that figure is not used."),
        "real_tape_anchor_bp": {k: _qs(v) for k, v in REAL_TAPE_ANCHOR_BP.items()},
        "bar_simulation_bias_bp": {k: _qs(v) for k, v in sh.exec_bias.items()},
        "alo_book_saving": dict(sh.alo_evidence),
        "risk_per_trade": _qs(RISK_PER_TRADE), "max_trade_notional": _qs(MAX_TRADE_NOTIONAL),
    }


HONESTY_NOTES: tuple[str, ...] = (
    "Every engine runs only inside its registered development window; every sealed holdout stays unopened.",
    "The upgrade stack was designed after the development failures were known, so the 40 % out-of-sample segment is "
    "pseudo out-of-sample. Only a fresh registration and its sealed holdout can confirm a lead.",
    "Legacy columns are compact replicas of the archived rules on the data on disk. replica_fidelity compares each one "
    "with the recorded study; a gap means the row is evidence about the replica, not the original.",
    "The bar-level maker simulator is optimistic. It is anchored to the real HL tape by difference-in-differences, and "
    "real tape outranks bar simulation.",
    "The stop rule is max(4x ATR, the legacy stop): an upgrade only widens a stop. A first pilot that used a pure 4x ATR stop "
    "on the Throne rules was discarded, and its 7 variants are counted in n_trials_effective.",
    "DSR is deflated by REGISTRY_TRIALS plus every configuration evaluated here, so RESURRECTED_PASS needs about 3x annual "
    "Sharpe over two to three years. That bar is deliberately hard.",
    "Nothing here places, modifies or cancels an order, or touches a key. A pass earns a registration and a paper shadow, never capital.",
)


def _validate_now_ms(now_ms: Any) -> int:
    if now_ms is None:
        return SAMPLE_NOW_MS
    if isinstance(now_ms, bool) or not isinstance(now_ms, int):
        raise ResurrectionLabError("BAD_NOW_MS", "now_ms must be an int (UTC ms) or None")
    if not (1_500_000_000_000 <= now_ms <= 4_102_444_800_000):
        raise ResurrectionLabError("BAD_NOW_MS", "now_ms is outside 2017..2100")
    return now_ms


def build_retired_resurrection_snapshot(data_dir: Path | str | None = None, now_ms: int | None = None,
                                        *, market: MarketData | None = None) -> dict[str, Any]:
    """Viewer-safe, SHA-256-sealed BEFORE vs AFTER resurrection snapshot for all 23 archived modules."""
    as_of = _validate_now_ms(now_ms)
    mkt = market if market is not None else load_market_data(data_dir)
    btc_mult, _, _ = daily_regime_multiplier(mkt.btc_daily.close)
    sh = _Shared(mkt, btc_mult)
    order = (["strategies.carry_maker_bounded", "strategies.carry_maker24"]
             + [s.strategy_id for s in CORE_SPECS if s.engine_kind != KIND_EXEC])
    core_results: dict[str, dict[str, Any]] = {}
    all_runs: dict[str, dict[str, EngineRun]] = {}
    proofs: list[dict[str, Any]] = []
    for sid in order:
        spec = SPEC_BY_ID[sid]
        res, runs, extra = evaluate_core(spec, sh)
        core_results[sid] = res
        all_runs[sid] = runs
        proofs.append(extra["proof"])
        if sid == "strategies.carry_maker_bounded":
            sh.alo_saving_bp, sh.alo_evidence = alo_book_saving_bp(runs[CFG_UPGRADED.config_id])
    results: list[dict[str, Any]] = []
    for spec in ARCHIVED_SPECS:
        if spec.role == ROLE_CORE:
            results.append(core_results[spec.strategy_id])
        else:
            results.append(companion_row(spec, core_results[spec.linked_core]))
    cores = [core_results[s.strategy_id] for s in CORE_SPECS]
    counts = {v: sum(1 for r in cores if r["verdict"] == v) for v in (VERDICT_PASS, VERDICT_BORDERLINE, VERDICT_FAILED)}
    with localcontext(_CTX):
        d_list = sorted(_d(r["deltas"]["sharpe_delta_oos"]) for r in cores)
        c_list = sorted(_d(r["deltas"]["cost_savings_bps_yr"]) for r in cores)
        avg_d = sum(d_list, Decimal(0)) / Decimal(len(cores))
        avg_c = sum(c_list, Decimal(0)) / Decimal(len(cores))
        med_d, med_c = d_list[len(d_list) // 2], c_list[len(c_list) // 2]
    coverage = _coverage(mkt)
    cohorts = {}
    for coh in COHORTS:
        rows = [r for r in results if r["cohort"] == coh]
        crs = [r for r in rows if r["evaluation_role"] == ROLE_CORE]
        with localcontext(_CTX):
            ad = (sum((_d(r["deltas"]["sharpe_delta_oos"]) for r in crs), Decimal(0)) / Decimal(len(crs))) if crs else Decimal(0)
        cohorts[coh] = {
            "modules": [r["strategy_id"] for r in rows], "module_count": len(rows), "core_engines": len(crs),
            "companion_harnesses": len(rows) - len(crs),
            "resurrected_pass": sum(1 for r in crs if r["verdict"] == VERDICT_PASS),
            "promising_borderline": sum(1 for r in crs if r["verdict"] == VERDICT_BORDERLINE),
            "still_failed_confirmed": sum(1 for r in crs if r["verdict"] == VERDICT_FAILED),
            "avg_sharpe_delta_oos": _qs(ad),
        }
    overall = _overall_origin(coverage)
    summary = {
        "total_archived_catalogued": len(ARCHIVED_SPECS), "core_engines_evaluated": len(CORE_SPECS),
        "companion_harnesses": len(COMPANION_SPECS),
        "resurrected_pass_count": counts[VERDICT_PASS], "promising_borderline_count": counts[VERDICT_BORDERLINE],
        "still_failed_confirmed_count": counts[VERDICT_FAILED],
        "avg_sharpe_delta_oos": _qs(avg_d), "avg_cost_savings_bps_yr": _qs(avg_c),
        "median_sharpe_delta_oos": _qs(med_d), "median_cost_savings_bps_yr": _qs(med_c),
        "averages_note": ("Means are dominated by the catastrophic legacy rows (market maker, gold SAR, Throne); "
                          "a large OOS Sharpe delta from -76 to -24 is still a dead strategy. Read the medians and verdicts."),
        "replica_gap_ids": [r["strategy_id"] for r in cores if r.get("replica_gap_flag")],
        "data_origin": overall, "dataset_coverage": coverage,
        "n_trials_effective": N_TRIALS_EFFECTIVE, "holdouts_respected": True,
        "all_causal_proofs_ok": all(p["causal_proof_ok"] for p in proofs),
        "resurrected_ids": [r["strategy_id"] for r in cores if r["verdict"] == VERDICT_PASS],
        "borderline_ids": [r["strategy_id"] for r in cores if r["verdict"] == VERDICT_BORDERLINE],
    }
    snapshot: dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "as_of_ms": as_of, "as_of_utc": _iso_ms(as_of),
        "registry_source": "apex/universal_strategy_infra_adapter.py CLOSED_STRATEGY_IDS (23 modules)",
        "statistics": {
            "n_trials_registry": REGISTRY_TRIALS, "new_trials_per_core": NEW_TRIALS_PER_CORE,
            "discarded_pilot_trials": DISCARDED_PILOT_TRIALS, "n_trials_effective": N_TRIALS_EFFECTIVE,
            "firm_sr_sd": _qs(DEFAULT_FIRM_SR_SD, 2), "is_fraction": _qs(IS_FRACTION, 2), "purge_fraction": _qs(PURGE_FRACTION, 2),
            "min_purge_days": MIN_PURGE_DAYS, "pbo_blocks": PBO_BLOCKS, "config_family": list(CONFIG_IDS),
            "verdict_bars": {"pass": {"sharpe_oos": _qs(BAR_PASS_SHARPE_OOS), "sharpe_full": _qs(BAR_PASS_SHARPE_FULL),
                                      "dsr": _qs(BAR_PASS_DSR), "pbo": _qs(BAR_PASS_PBO), "max_dd_pct": _qs(BAR_PASS_MAX_DD_PCT),
                                      "trade_count": BAR_PASS_MIN_TRADES, "sharpe_delta_oos_gt": _qs(BAR_MIN_SHARPE_DELTA_OOS)},
                             "borderline": {"sharpe_oos": _qs(BAR_BORDER_SHARPE_OOS), "sharpe_delta_oos_gt": _qs(BAR_MIN_SHARPE_DELTA_OOS)},
                             "execution_overlays_also_need": "registered real-tape bar (mean saving > 1.5 bp, t >= 2, both sides > 0)"},
        },
        "upgrade_flags": list(UPGRADE_FLAGS),
        "cost_model": _cost_model_record(sh),
        "summary": summary,
        "cohorts": cohorts,
        "results": results,
        "resurrected_portfolio_ab": portfolio_ab(cores, all_runs),
        "causality_proof": {"all_ok": summary["all_causal_proofs_ok"], "method": "prefix_sha256 under tail mutation + one-step leak negative control",
                            "engines": proofs},
        "honesty_notes": list(HONESTY_NOTES),
    }
    bad = find_viewer_safety_violations(snapshot)
    if bad:
        raise ResurrectionLabError("VIEWER_SAFETY_VIOLATION", ", ".join(bad[:10]))
    snapshot["snapshot_sha256"] = _sha256(snapshot)
    return snapshot


def verify_resurrection_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Constant-time seal check plus viewer-safety re-audit."""
    if not isinstance(snapshot, Mapping):
        return False
    digest = snapshot.get("snapshot_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or snapshot.get("schema") != SCHEMA:
        return False
    if find_viewer_safety_violations(snapshot):
        return False
    unsigned = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = _sha256(unsigned)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


def _summary_lines(snap: Mapping[str, Any]) -> list[str]:
    s = snap["summary"]
    lines = [f"schema {snap['schema']}  data_origin {s['data_origin']}  n_trials_effective {s['n_trials_effective']}",
             f"RESURRECTED_PASS {s['resurrected_pass_count']}  PROMISING_BORDERLINE_SHADOW {s['promising_borderline_count']}  "
             f"STILL_FAILED_CONFIRMED {s['still_failed_confirmed_count']}  companions {s['companion_harnesses']}",
             f"avg sharpe_delta_oos {s['avg_sharpe_delta_oos']}  avg cost_savings_bps_yr {s['avg_cost_savings_bps_yr']}  "
             f"all causal proofs ok {s['all_causal_proofs_ok']}"]
    for r in snap["results"]:
        if r["before"] is None:
            lines.append(f"  {r['strategy_id']:<44} {r['verdict']} -> {r['linked_core_verdict']}")
            continue
        lines.append(f"  {r['strategy_id']:<44} {r['verdict']:<28} SR oos {r['before']['sharpe_oos']:>9} -> {r['after']['sharpe_oos']:>9}"
                     f"  DD {r['after']['max_dd_pct']:>8}%  DSR {r['dsr']['after']['dsr']}  PBO {r['pbo']['pbo']}")
    lines.append(f"snapshot_sha256 {snap['snapshot_sha256']}")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wave 34-A retired & archived strategy resurrection lab (paper only).")
    ap.add_argument("--data-dir", default=None, help="data/ directory (default: <repo>/data; benchmark where absent)")
    ap.add_argument("--now-ms", type=int, default=None)
    ap.add_argument("--json", action="store_true", help="print the full sealed snapshot as JSON")
    args = ap.parse_args(argv)
    snap = build_retired_resurrection_snapshot(args.data_dir, args.now_ms)
    if args.json:
        print(json.dumps(snap, indent=1, sort_keys=True))
    else:
        print("\n".join(_summary_lines(snap)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
