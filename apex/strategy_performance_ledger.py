"""Wave 34-C (Pure Lane A): Unified All-Strategy and Combined Meta-Strategy Performance Ledger.

One honest, dashboard-ready, viewer-safe ledger that answers two owner questions:

1. How does the **combined meta-strategy** perform, before versus after the Wave 26-34 upgrades,
   against buy-and-hold BTC, on the same real data window (with a chart-ready equity and
   drawdown series and a per-sleeve attribution)?
2. How does **every catalogued strategy** (old legacy, new Wave 26-32, retired/archived, live paper
   books) perform, in one filterable table, with the evidence behind each number named?

Nothing here is invented. Every number carries a ``data_provenance`` tag:

``REAL_PARQUET_WALKFORWARD``
    Computed in this module, causally, from real local ``data/`` parquets (HL daily bars and
    funding, Binance funding and closes, HL ``xyz`` weekend panel) through the repo's own verified
    engine (``apex.master_fund_compound_study``): legacy risk policy (25% drawdown throttle plus
    flat 10% stop) versus upgraded policy (BTC-MA200/box-stress regime gate plus ATR(20)x4 stop),
    same weights, same taker costs. No parameter is fitted; the chronological 60/40 split (5-day
    embargo) is for reporting only. Sleeves that are *family proxies* say so in
    ``evaluation_fidelity``; they are daily-bar implementations of a signal family, never the
    registered module's live code path.
``MASTER_FUND_AB_VERIFIED``
    Loaded verbatim from ``master_fund_ab.json`` (``apex.master_fund_ab.v1``).
``LIVE_PAPER_TAPE``
    Read from the live ticking paper books through ``apex.paper_book_health_auditor``.
``RETIRED_RESURRECTION_AB``
    Loaded from ``retired_resurrection_lab.json`` when that file exists (the loader is tolerant and
    counts every entry it cannot parse).
``SUBSYSTEM_MEASURED``
    A structural yield, cost or edge estimate from a verified subsystem (collateral stacking,
    composable pod, 15-venue edge matrix). It is **not** a trading Sharpe and **not** realized PnL;
    the subsystem's own ``data_source`` is carried alongside (several are ``OFFLINE_FIXTURE``).
``PERSISTED_ENGINE_RUN_REAL_DATA``
    Per-sleeve standalone stats loaded from the repo's persisted real-data grand-stack run
    (``grand_main_summary.json``). Full-sample, not re-computed here, no out-of-sample split.
``CI_DETERMINISTIC_BENCHMARK``
    Used only when the local ``data/`` directory does not exist (CI). The panel is a deterministic
    multi-regime fixture; every computed number is flagged and must never be read as market evidence.
``INFRA_OR_SUPPORT_MODULE``
    Non-trading helper, router, loader or auditor. No Sharpe is ever invented for it.
``NOT_YET_BACKTESTED``
    A trading module whose evidence needs tick, L2, on-chain, options or external-venue data that
    the local daily bars cannot supply. Honest blank, not a zero.
``ARCHIVED_RECORDED_FAILURE``
    (Wave 46-B) A retired module whose failed study is recorded in the strategy registry and that no
    resurrection-lab artifact re-scored. Honest blank: the recorded failure stands, no number is shown.

Wave 46-B completeness layers (read-only, allowlisted, fail-closed; never a new number):
    - ``retired_resurrection_lab.json`` is read with its own field names (``sharpe_full``/``sharpe_oos``,
      entry-level ``dsr``/``pbo``) and its own verdict, so a re-scored retired module is never shown as
      un-backtested; companion study/paper harnesses point at their re-scored core engine.
    - Sealed Wave 26-46 engine snapshots under ``state/`` (schema, paper posture and ``snapshot_sha256``
      re-verified byte-exactly) speak for the module that produced them (``OWN_MODULE_SNAPSHOT``) or for
      a module of the same signal family (``FAMILY_ENGINE_SNAPSHOT``, never presented as its own code
      path). A real-data backtest maps to ``PERSISTED_ENGINE_RUN_REAL_DATA``; a model, premise test or
      shadow-decision run maps to ``SUBSYSTEM_MEASURED`` and claims no edge.
    - The live-marked edge book's per-family paper tape and the live read-only scanners' telemetry are
      ``LIVE_PAPER_TAPE`` (paper money, no Sharpe from a days-long tape).
    - A module with no evidence that needs a feed this host does not record is
      ``AWAITING_EXTERNAL_VENUE_DATA`` and names the feed.

Combined meta-strategy (``meta_strategy_combined``)
    Four portfolios on the same dates: ``LEGACY_EQUAL_UNUPGRADED`` (legacy arms, equal weight),
    ``UPGRADED_STANDALONE_META`` (upgraded arms, equal weight, no stacking),
    ``UPGRADED_STACKED_META_COMBINED`` (upgraded arms + causal inverse-volatility weights + BOCPD-style
    changepoint attenuation + Center Book internal crossing credit computed from the sleeves' real
    per-coin weights, minus the cost of rescaling the book) and ``BTC_BUY_AND_HOLD``. The
    Collateral Stacking yield overlay is reported **separately** (``alpha_*`` versus
    ``total_with_collateral_*``) and never inside the alpha numbers.

Honesty rules enforced here (see ``assumptions`` in the snapshot):
    - Both arms pay the same taker fee and slippage; no maker (ALO) fill credit is taken, because the
      repo's own ``carry_maker24`` / ``carry_maker_bounded`` studies closed failed.
    - Firm-trial DSR (``REGISTRY_TRIALS``) and CSCV PBO are reported next to every Sharpe; the
      pre-registered bars (OOS Sharpe >= 0.50, DSR >= 0.90, PBO <= 0.50, max DD <= 25%) decide the
      verdict, not the size of the Sharpe.
    - ``ab_superiority_confirmed`` in the master fund A/B is a paired-delta statement. Its
      ``overall_verdict`` is reported next to it and is not softened.

Invariants: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, zero ``apex.live`` imports,
zero network I/O, zero order paths, zero writes, no ``float`` anywhere in this file (exact
``decimal.Decimal`` for returns, fees and statistics). The only wall-clock read is one optional read
when ``now_ms`` is not supplied. The snapshot (``schema = "apex.strategy_performance_ledger.v1"``) is
viewer-safe (no floats, secrets, URLs, host paths or raw wallets) and sealed with ``snapshot_sha256``.

CLI:
  python -m apex.strategy_performance_ledger --json [--data-dir PATH] [--state-dir PATH] [--now-ms N]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from apex import master_fund_compound_study as mfs
from apex.paper_book_health_auditor import build_paper_book_health_snapshot
from apex.universal_strategy_infra_adapter import (
    BOCPD_SHOCK_ATTENUATION,
    SIZE_MULT_CAP,
    SIZE_MULT_FLOOR,
    build_universal_strategy_registry,
    find_viewer_safety_violations,
    summarize_registry,
)

# ---------------------------------------------------------------------------
# Constitutional constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.strategy_performance_ledger.v1"
WAVE: str = "34-C"
TARGET_CONTROL_CENTER_VERSION: str = "21.15.0"

PROV_REAL = "REAL_PARQUET_WALKFORWARD"
PROV_MASTER = "MASTER_FUND_AB_VERIFIED"
PROV_PAPER = "LIVE_PAPER_TAPE"
PROV_RETIRED = "RETIRED_RESURRECTION_AB"
PROV_SUBSYSTEM = "SUBSYSTEM_MEASURED"
PROV_CI = "CI_DETERMINISTIC_BENCHMARK"
PROV_INFRA = "INFRA_OR_SUPPORT_MODULE"
PROV_PERSISTED = "PERSISTED_ENGINE_RUN_REAL_DATA"
PROV_NONE = "NOT_YET_BACKTESTED"
PROV_ARCHIVED = "ARCHIVED_RECORDED_FAILURE"
DATA_PROVENANCE_TAGS: Tuple[str, ...] = (
    PROV_REAL, PROV_MASTER, PROV_PAPER, PROV_RETIRED, PROV_SUBSYSTEM,
    PROV_CI, PROV_INFRA, PROV_PERSISTED, PROV_NONE, PROV_ARCHIVED,
)

ORIGIN_LOCAL = "LOCAL_PARQUET"
ORIGIN_CI = "CI_DETERMINISTIC_BENCHMARK"
ORIGIN_INSUFFICIENT = "LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED"

CAT_META = "COMBINED_META"
CAT_OLD = "OLD_LEGACY"
CAT_NEW = "NEW_WAVE26_32"
CAT_RETIRED = "RETIRED_ARCHIVED"
CAT_PAPER = "LIVE_PAPER_BOOK"
CAT_HELPER = "SUPPORT_HELPER"
CATEGORIES: Tuple[str, ...] = (CAT_META, CAT_OLD, CAT_NEW, CAT_RETIRED, CAT_PAPER, CAT_HELPER)

FID_ENGINE = "MASTER_FUND_ENGINE_RERUN"
FID_PROXY = "FAMILY_PROXY_DAILY_BARS"

# --------------------------------------------------------------------------- numerics

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HALF = D("0.5")
HUNDRED = D("100")
TEN_THOUSAND = D("10000")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_MAX_ABS = D("1e18")
ANNUAL_DAYS = 365

# Walk-forward reporting split (no parameter is fitted, so this is a reporting split only)
IS_FRACTION_NUM = 6
IS_FRACTION_DEN = 10
EMBARGO_DAYS = 5
MIN_STAT_DAYS = 30

# Pre-registered promotion bars (docs/pending/master_fund_compound_fusion.md)
BAR_OOS_SHARPE = D("0.50")
BAR_DSR = D("0.90")
BAR_PBO_MAX = D("0.50")
BAR_MAX_DD_PCT = D("25.00")

# Stacking constants
STACK_VOL_WINDOW = 60
STACK_MIN_OBS = 20
CP_SHORT = 5
CP_LONG = 60
CP_MIN_OBS = 30
EQUITY_CURVE_TARGET_POINTS = 80

# Sleeve signal constants (fixed a priori, never tuned)
REBALANCE_WEEKDAY = 0  # Monday UTC, as the carry book
MIN_ELIGIBLE_COINS = 6
TSMOM_LOOKBACKS = (20, 60, 120)
TSMOM_ENTRY_Z = D("0.50")
TSMOM_TARGET_DAILY_VOL = D("0.02")
TSMOM_MAX_GROSS = D("1.5")
SLEEVE_COIN_CAP = D("0.20")
VOL_WINDOW = 20
VOL_MIN_OBS = 15

# Artifact reader limits
MAX_ARTIFACT_BYTES = 8_000_000
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet"})

ARTIFACT_PATHS: Mapping[str, str] = {
    "master_fund_ab": "master_fund_ab.json",
    "retired_lab": "retired_resurrection_lab.json",
    "grand_main": "paper/grand_main_stack/grand_main_summary.json",
    "edge_matrix": "cross_exchange_edge_matrix.json",
    "composable_pod": "composable_pod_stack.json",
    # Despite the name this file holds only telemetry of offline engines (collateral stacking,
    # center book, BOCPD). Only an allowlist of scalar fields is ever read from it.
    "frontier": "secrets_frontier_live.json",
}


class LedgerError(ValueError):
    """Fail-closed ledger error with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# ---------------------------------------------------------------------------
# Small exact-Decimal helpers
# ---------------------------------------------------------------------------


def _is_num(value: Any) -> bool:
    return isinstance(value, (Decimal, int)) and not isinstance(value, bool)


def _dec(value: Any, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None) -> Optional[Decimal]:
    """Parse a Decimal/int/str into a finite bounded Decimal, else None (never raises)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, Decimal):
            out = value
        elif isinstance(value, int):
            out = D(value)
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 40:
                return None
            out = D(text)
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not out.is_finite() or abs(out) > _MAX_ABS:
        return None
    if lo is not None and out < lo:
        return None
    if hi is not None and out > hi:
        return None
    return out


def _q(value: Decimal, quantum: Decimal) -> Decimal:
    with localcontext(_CTX):
        return value.quantize(quantum, rounding=ROUND_HALF_EVEN)


def _s(value: Optional[Decimal], quantum: Decimal = Q4) -> Optional[str]:
    """Quantized Decimal string (or None). Fails closed on non-finite values."""
    if value is None:
        return None
    if not value.is_finite():
        raise LedgerError("NON_FINITE_NUMBER", "refusing to export NaN/Inf")
    return str(_q(value, quantum))


def _mean(values: Sequence[Decimal]) -> Decimal:
    return sum(values, ZERO) / D(len(values))


def _std(values: Sequence[Decimal]) -> Decimal:
    n = len(values)
    if n < 2:
        return ZERO
    m = _mean(values)
    var = sum(((v - m) * (v - m) for v in values), ZERO) / D(n - 1)
    return var.sqrt() if var > ZERO else ZERO


def _corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Optional[Decimal]:
    n = len(xs)
    if n < MIN_STAT_DAYS or n != len(ys):
        return None
    mx, my = _mean(xs), _mean(ys)
    sxx = sum(((x - mx) * (x - mx) for x in xs), ZERO)
    syy = sum(((y - my) * (y - my) for y in ys), ZERO)
    if sxx <= ZERO or syy <= ZERO:
        return None
    sxy = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO)
    return sxy / (sxx * syy).sqrt()


def _clamp(value: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    return max(lo, min(hi, value))


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_obj(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj).encode("ascii")).hexdigest()


_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:+\- ]{1,80}$")


def _label(value: Any, default: str = "UNPARSEABLE_LABEL") -> str:
    """Allowlisted short label copied from an artifact (never free text, never a path)."""
    if isinstance(value, str) and _LABEL_RE.match(value):
        return value
    return default


def _text(value: Any, default: str = "", max_len: int = 220) -> str:
    """Short free text from an already-sanitized upstream artifact: ASCII only, one line, bounded."""
    if not isinstance(value, str):
        return default
    clean = "".join(ch if (32 <= ord(ch) < 127) else " - " for ch in value)
    clean = " ".join(clean.split())[:max_len]
    return clean or default


def _iso_close_ts(day: str) -> str:
    """A daily bar is labelled by its open; it closes 24 h later (GROUND_TRUTH bar convention)."""
    return (date.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")


# ---------------------------------------------------------------------------
# Bounded, fail-closed artifact reader (read-only, allowlisted names, strict JSON)
# ---------------------------------------------------------------------------


def _reject_constant(token: str) -> Any:
    raise LedgerError("NON_FINITE_JSON_CONSTANT", token)


def _no_dup_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise LedgerError("DUPLICATE_JSON_KEY", key)
        out[key] = val
    return out


@dataclass
class ArtifactLog:
    entries: List[Dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, status: str, file_sha256: Optional[str] = None) -> None:
        row: Dict[str, Any] = {"artifact": name, "status": status}
        if file_sha256:
            row["file_sha256"] = file_sha256
        self.entries.append(row)


class _NumTok(Decimal):
    """A JSON number parsed exactly that remembers its source token (byte-exact seal re-verification)."""

    raw: str

    def __new__(cls, text: str) -> "_NumTok":
        obj = Decimal.__new__(cls, text)
        obj.raw = text
        return obj


def _canon_seal(obj: Any, ascii_only: bool) -> str:
    """``json.dumps(obj, sort_keys=True, separators=(",", ":"))`` re-built with the original number tokens."""
    if isinstance(obj, Mapping):
        return "{" + ",".join(
            json.dumps(str(k), ensure_ascii=ascii_only) + ":" + _canon_seal(obj[k], ascii_only) for k in sorted(obj)) + "}"
    if isinstance(obj, list):
        return "[" + ",".join(_canon_seal(v, ascii_only) for v in obj) + "]"
    if isinstance(obj, _NumTok):
        return obj.raw
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if obj is None:
        return "null"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=ascii_only)
    raise LedgerError("UNSEALABLE_JSON_TYPE", type(obj).__name__)


def _seal_ok(obj: Mapping[str, Any], seal_field: str = "snapshot_sha256") -> bool:
    """``seal_field`` equals SHA-256 of the sorted compact body without it (the Stage 27-51 seal is ``snapshot_sha256``;
    ``apex.solana_speed_stack.v1`` is sealed by ``content_sha256``, the field intel_aggregator verifies). Never raises."""
    claimed = obj.get(seal_field)
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    body = {k: v for k, v in obj.items() if k != seal_field}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(_canon_seal(body, ascii_only).encode("utf-8")).hexdigest()
        except (LedgerError, RecursionError, TypeError, ValueError):
            return False
        if hmac.compare_digest(digest, claimed):
            return True
    return False


def _read_artifact(state_dir: Optional[Path], key: str, log: ArtifactLog) -> Optional[Dict[str, Any]]:
    """Read one allowlisted state artifact. Never raises; records why it was refused."""
    data, _digest = _read_state_json(state_dir, ARTIFACT_PATHS[key], log)
    return data


def _read_state_json(
    state_dir: Optional[Path], rel: str, log: ArtifactLog, *, log_name: Optional[str] = None,
    keep_tokens: bool = False, log_success: bool = True,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Bounded, strict, read-only JSON object reader for one relative path under ``state_dir``.

    Returns ``(object, file_sha256)`` or ``(None, None)``; never raises and logs every refusal.
    """
    name = log_name or rel.rsplit("/", 1)[-1]
    if state_dir is None:
        log.add(name, "ABSENT_NO_STATE_DIR")
        return None, None
    try:
        root = state_dir.resolve()
        path = root.joinpath(*rel.split("/"))
        if any(part.lower() in _FORBIDDEN_STATE_PARTS for part in path.parts):
            log.add(name, "REFUSED_FORBIDDEN_PATH")
            return None, None
        if not path.exists():
            log.add(name, "ABSENT")
            return None, None
        if path.is_symlink() or not path.is_file():
            log.add(name, "REFUSED_NOT_REGULAR_FILE")
            return None, None
        resolved = path.resolve()
        if root not in resolved.parents:
            log.add(name, "REFUSED_OUTSIDE_STATE_DIR")
            return None, None
        if path.stat().st_size > MAX_ARTIFACT_BYTES:
            log.add(name, "REFUSED_TOO_LARGE")
            return None, None
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            parse_float=_NumTok if keep_tokens else D,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_dup_pairs,
        )
    except LedgerError as exc:
        log.add(name, f"REFUSED_{exc.code}")
        return None, None
    except (OSError, UnicodeDecodeError, ValueError, InvalidOperation, RecursionError):
        log.add(name, "REFUSED_UNREADABLE_OR_CORRUPT")
        return None, None
    if not isinstance(data, dict):
        log.add(name, "REFUSED_NOT_AN_OBJECT")
        return None, None
    digest = hashlib.sha256(raw).hexdigest()
    if log_success:
        log.add(name, "LOADED", digest)
    return data, digest


def _get(obj: Any, *path: str) -> Any:
    cur = obj
    for part in path:
        if not isinstance(cur, Mapping) or part not in cur:
            return None
        cur = cur[part]
    return cur


# ---------------------------------------------------------------------------
# Market panel: real local data, or a deterministic multi-regime CI fixture
# ---------------------------------------------------------------------------

CI_FIXTURE_COINS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI")
CI_FIXTURE_START = date(2023, 10, 1)
CI_FIXTURE_END = date(2026, 9, 30)
# (end_day_index_exclusive, market drift/day, market vol/day, funding level/day)
_CI_REGIMES: Tuple[Tuple[int, str, str, str], ...] = (
    (150, "0.0030", "0.020", "0.00030"),    # bull
    (300, "0.0000", "0.018", "0.00010"),    # chop
    (380, "-0.0080", "0.045", "-0.00010"),  # crash
    (600, "-0.0010", "0.025", "0.00005"),   # grind lower
    (800, "0.0025", "0.022", "0.00025"),    # recovery
    (950, "0.0000", "0.030", "0.00015"),    # high-vol chop
    (10_000, "0.0020", "0.020", "0.00030"),  # bull
)


@dataclass(frozen=True)
class MarketBundle:
    panel: Optional[mfs.CryptoCompoundPanel]
    xyz_panel: Optional[mfs.XyzWeekendPanel]
    data_origin: str
    notes: Tuple[str, ...]


class _Lcg:
    """Integer-only LCG (no floats, no libm): identical on every platform."""

    def __init__(self, stream: int) -> None:
        self.state = (0x9E3779B97F4A7C15 * (stream + 1)) % (1 << 64)

    def _next(self) -> int:
        self.state = (self.state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        return self.state >> 40  # 24 bits

    def normal(self) -> Decimal:
        """Irwin-Hall(12) - 6: mean 0, variance 1, integer-exact."""
        total = 0
        for _ in range(12):
            total += self._next()
        return D(total) / D(1 << 24) - D(6)


def _build_ci_fixture_panel() -> mfs.CryptoCompoundPanel:
    """Deterministic multi-regime panel (bull, chop, crash, grind, recovery) for CI only."""
    n_days = (CI_FIXTURE_END - CI_FIXTURE_START).days + 1
    dates = tuple((CI_FIXTURE_START + timedelta(days=i)).isoformat() for i in range(n_days))
    coins = CI_FIXTURE_COINS
    mkt = _Lcg(1)
    rngs = {c: _Lcg(100 + k) for k, c in enumerate(coins)}
    frng = {c: _Lcg(200 + k) for k, c in enumerate(coins)}
    brng = {c: _Lcg(300 + k) for k, c in enumerate(coins)}
    beta = {c: D("1.00") + D(k) * D("0.07") for k, c in enumerate(coins)}
    idio_vol = {c: D("0.012") + D(k) * D("0.0015") for k, c in enumerate(coins)}
    idio_drift = {c: (D(k) - D("4.5")) * D("0.00004") for k, c in enumerate(coins)}
    px = {c: D("100") for c in coins}
    px_min = D("0.0001")

    hl_ohlc: Dict[str, Dict[str, mfs.DailyOHLC]] = {c: {} for c in coins}
    hl_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    bn_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    bn_c: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    peak: Dict[str, Dict[str, Decimal]] = {c: {} for c in coins}
    pin: Dict[str, Dict[str, bool]] = {c: {} for c in coins}
    btc: Dict[str, Decimal] = {}

    with localcontext(_CTX):
        for i, d in enumerate(dates):
            for end_idx, drift_s, vol_s, fund_s in _CI_REGIMES:
                if i < end_idx:
                    drift, vol, fund = D(drift_s), D(vol_s), D(fund_s)
                    break
            m_ret = drift + vol * mkt.normal()
            for c in coins:
                z = rngs[c].normal()
                ret = _clamp(beta[c] * m_ret + idio_vol[c] * z + idio_drift[c], D("-0.45"), D("0.60"))
                prev = px[c]
                close = _q(max(px_min, prev * (ONE + ret)), D("0.0001"))
                gap = _q(ret * D("0.2") + idio_vol[c] * D("0.1") * z, D("0.000001"))
                open_ = _q(max(px_min, prev * (ONE + gap)), D("0.0001"))
                wick_up = abs(idio_vol[c] * rngs[c].normal()) * D("0.5") + vol * D("0.2")
                wick_dn = abs(idio_vol[c] * rngs[c].normal()) * D("0.5") + vol * D("0.2")
                high = _q(max(open_, close) * (ONE + wick_up), D("0.0001"))
                low = _q(max(px_min, min(open_, close) * (ONE - min(wick_dn, D("0.9")))), D("0.0001"))
                high = max(high, open_, close)
                low = min(low, open_, close)
                px[c] = close
                hl_ohlc[c][d] = mfs.DailyOHLC(open=open_, high=high, low=low, close=close)
                f_hl = _q(fund * (ONE + (beta[c] - ONE)) + D("0.00005") * frng[c].normal(), D("0.00000001"))
                hl_f[c][d] = f_hl
                bn_f[c][d] = _q(f_hl + D("0.00003") * frng[c].normal(), D("0.00000001"))
                bn_c[c][d] = _q(max(px_min, close * (ONE + D("0.0004") * brng[c].normal())), D("0.0001"))
                peak[c][d] = ZERO
                pin[c][d] = False
            btc[d] = px["BTC"]
    return mfs.CryptoCompoundPanel(
        dates=dates,
        coins=coins,
        hl_ohlc=hl_ohlc,
        hl_funding=hl_f,
        binance_funding=bn_f,
        binance_closes=bn_c,
        btc_closes=btc,
        hl_hourly_peak_abs=peak,
        hl_cap_pin_accelerating=pin,
    )


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _load_market_panel(data_dir: Optional[Path | str]) -> MarketBundle:
    """Real causal daily panel from local ``data/`` parquets, or the deterministic CI fixture.

    - ``data_dir`` missing (``None`` resolves to ``<repo>/data``) -> ``CI_DETERMINISTIC_BENCHMARK``.
    - ``data_dir`` exists but the panel cannot be built -> ``LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED``
      (no computed number is produced, nothing is silently replaced by the fixture).
    """
    root = Path(data_dir) if data_dir is not None else _default_repo_root() / "data"
    if not root.is_dir():
        return MarketBundle(_build_ci_fixture_panel(), None, ORIGIN_CI, ("LOCAL_DATA_DIR_ABSENT_USING_CI_FIXTURE",))
    notes: List[str] = []
    try:
        panel = mfs.load_local_crypto_compound_panel(root)
    except Exception as exc:  # noqa: BLE001 - any loader failure must fail closed, never fall back
        return MarketBundle(None, None, ORIGIN_INSUFFICIENT, (f"CRYPTO_PANEL_UNAVAILABLE:{type(exc).__name__}",))
    xyz: Optional[mfs.XyzWeekendPanel] = None
    try:
        xyz = mfs.load_local_xyz_weekend_panel(root)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"XYZ_WEEKEND_PANEL_UNAVAILABLE:{type(exc).__name__}")
    return MarketBundle(panel, xyz, ORIGIN_LOCAL, tuple(notes))


# ---------------------------------------------------------------------------
# Causal sleeve signal builders (pure functions of the panel prefix)
# ---------------------------------------------------------------------------


class _Feat:
    """Aligned per-coin daily features. Every accessor at index ``i`` uses data at or before ``i``."""

    def __init__(self, panel: mfs.CryptoCompoundPanel) -> None:
        self.dates: List[str] = list(panel.dates)
        self.coins: List[str] = list(panel.coins)
        n = len(self.dates)
        self.n = n
        self.close: Dict[str, List[Optional[Decimal]]] = {}
        self.ret1: Dict[str, List[Optional[Decimal]]] = {}
        self.f_hl: Dict[str, List[Optional[Decimal]]] = {}
        for c in self.coins:
            bars = panel.hl_ohlc.get(c, {})
            cl = [(bars[d].close if d in bars else None) for d in self.dates]
            self.close[c] = cl
            self.ret1[c] = [None] + [
                (cl[i] / cl[i - 1] - ONE) if (cl[i] is not None and cl[i - 1] is not None) else None
                for i in range(1, n)
            ]
            fmap = panel.hl_funding.get(c, {})
            self.f_hl[c] = [fmap.get(d) for d in self.dates]
        bt = [panel.btc_closes[d] for d in self.dates]
        self.btc_ret1: List[Optional[Decimal]] = [None] + [bt[i] / bt[i - 1] - ONE for i in range(1, n)]

    def ret_between(self, c: str, i_from: int, i_to: int) -> Optional[Decimal]:
        if i_from < 0 or i_to >= self.n or i_from >= i_to:
            return None
        a, b = self.close[c][i_from], self.close[c][i_to]
        if a is None or b is None or a <= ZERO:
            return None
        return b / a - ONE

    def ret_k(self, c: str, i: int, k: int) -> Optional[Decimal]:
        return self.ret_between(c, i - k, i)

    def vol(self, c: str, i: int) -> Optional[Decimal]:
        window = [r for r in self.ret1[c][max(1, i - VOL_WINDOW + 1): i + 1] if r is not None]
        if len(window) < VOL_MIN_OBS:
            return None
        v = _std(window)
        return v if v > ZERO else None

    def funding_window(self, c: str, i: int, window: int, min_obs: int) -> Optional[List[Decimal]]:
        vals = [f for f in self.f_hl[c][max(0, i - window + 1): i + 1] if f is not None]
        return vals if len(vals) >= min_obs else None


WeightFn = Callable[[_Feat, int], Optional[Dict[str, Decimal]]]


def _ls_thirds(scores: Mapping[str, Decimal], *, long_low: bool) -> Optional[Dict[str, Decimal]]:
    """Dollar-neutral long/short on the extreme thirds, gross 1.0, deterministic tie-break by name."""
    n = len(scores)
    if n < MIN_ELIGIBLE_COINS:
        return None
    items = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))
    k = max(1, n // 3)
    low, high = items[:k], items[-k:]
    longs, shorts = (low, high) if long_low else (high, low)
    w = _q(ONE / TWO / D(k), Q6)
    out = {c: w for c, _ in longs}
    out.update({c: -w for c, _ in shorts})
    return out


def _w_tsmom(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """Vol-targeted time-series momentum (trend_vt family): blended 20/60/120d z-score sign."""
    scores: Dict[str, Tuple[Decimal, Decimal]] = {}
    for c in f.coins:
        v = f.vol(c, i)
        if v is None:
            continue
        zs: List[Decimal] = []
        for k in TSMOM_LOOKBACKS:
            r = f.ret_k(c, i, k)
            if r is None:
                zs = []
                break
            zs.append(r / (v * D(k).sqrt()))
        if zs:
            scores[c] = (_mean(zs), v)
    if len(scores) < MIN_ELIGIBLE_COINS:
        return None
    n = D(len(scores))
    raw: Dict[str, Decimal] = {}
    for c, (z, v) in scores.items():
        if z >= TSMOM_ENTRY_Z:
            sign = ONE
        elif z <= -TSMOM_ENTRY_Z:
            sign = -ONE
        else:
            continue
        size = _clamp(TSMOM_TARGET_DAILY_VOL / v, D("0.25"), TWO)
        raw[c] = sign * min(SLEEVE_COIN_CAP, size / n)
    gross = sum((abs(x) for x in raw.values()), ZERO)
    scale = ONE if gross <= TSMOM_MAX_GROSS else TSMOM_MAX_GROSS / gross
    return {c: _q(x * scale, Q6) for c, x in raw.items()}


def _w_xsmom(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """Cross-sectional momentum (crypto_factor_model family): 30d return skipping the last 3 days."""
    scores = {c: r for c in f.coins if (r := f.ret_between(c, i - 33, i - 3)) is not None}
    return _ls_thirds(scores, long_low=False)


def _w_resmom(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """BTC-residual momentum (orthogonal_factors family): 60d beta, residual return over [i-33, i-3]."""
    scores: Dict[str, Decimal] = {}
    for c in f.coins:
        pairs = [
            (f.ret1[c][j], f.btc_ret1[j])
            for j in range(i - 59, i + 1)
            if j >= 1 and f.ret1[c][j] is not None and f.btc_ret1[j] is not None
        ]
        if len(pairs) < 40:
            continue
        xs = [p[1] for p in pairs]
        ys = [p[0] for p in pairs]
        mx, my = _mean(xs), _mean(ys)
        var = sum(((x - mx) * (x - mx) for x in xs), ZERO)
        if var <= ZERO:
            continue
        beta = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO) / var
        resid = ZERO
        n_obs = 0
        for j in range(i - 32, i - 2):
            rc, rb = f.ret1[c][j], f.btc_ret1[j]
            if rc is None or rb is None:
                continue
            resid += rc - beta * rb
            n_obs += 1
        if n_obs >= 25:
            scores[c] = resid
    return _ls_thirds(scores, long_low=False)


def _w_rev(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """Market-residual reversion (stat_arb_pca family, one-factor proxy): fade the 7d cross-section residual."""
    r7 = {c: r for c in f.coins if (r := f.ret_k(c, i, 7)) is not None}
    if len(r7) < MIN_ELIGIBLE_COINS:
        return None
    mkt = _mean(list(r7.values()))
    return _ls_thirds({c: r - mkt for c, r in r7.items()}, long_low=True)


def _w_fundir(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """Funding information-ratio carry (funding_persistence family): short high 30d mean/std funding."""
    scores: Dict[str, Decimal] = {}
    for c in f.coins:
        vals = f.funding_window(c, i, 30, 20)
        if vals is None:
            continue
        sd = _std(vals)
        if sd > ZERO:
            scores[c] = _mean(vals) / sd
    return _ls_thirds(scores, long_low=True)


def _w_leaky_forward(f: _Feat, i: int) -> Optional[Dict[str, Decimal]]:
    """NEGATIVE CONTROL ONLY: ranks on the next 5 days' return (lookahead). Never used for evidence."""
    scores = {c: r for c in f.coins if (r := f.ret_between(c, i, i + 5)) is not None}
    return _ls_thirds(scores, long_low=False)


def _weekly_weights(f: _Feat, fn: WeightFn) -> Dict[str, Dict[str, Decimal]]:
    """Rebalance on Mondays; hold (re-emit) the previous target on other days."""
    out: Dict[str, Dict[str, Decimal]] = {}
    held: Dict[str, Decimal] = {}
    with localcontext(_CTX):
        for i, d in enumerate(f.dates):
            if date.fromisoformat(d).weekday() == REBALANCE_WEEKDAY:
                target = fn(f, i)
                if target is not None:
                    held = target
            out[d] = dict(held)
    return out


GENERIC_SLEEVE_FNS: Mapping[str, WeightFn] = {
    "TSMOM": _w_tsmom,
    "XSMOM": _w_xsmom,
    "REV": _w_rev,
    "RESMOM": _w_resmom,
    "FUNDIR": _w_fundir,
}


# ---------------------------------------------------------------------------
# Sleeve registry (what is computed here and which catalogued module it speaks for)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SleeveSpec:
    key: str
    label: str
    registry_ids: Tuple[str, ...]
    fidelity: str
    retired: bool
    meta_eligible: bool
    plain: str
    caveat: str = ""


SLEEVE_SPECS: Tuple[SleeveSpec, ...] = (
    SleeveSpec("CARRY_XS", "Cross-sectional funding carry", ("carry_exec.engine",), FID_ENGINE, False, True,
               "Binance-ranked weekly long-low/short-high funding carry on HL perps (the hl_core carry book). "
               "Legacy arm = HL-ranked with drawdown throttle and flat stop; upgraded arm = Binance-ranked with "
               "regime gate, ATR stop and the H7 convergence overlay.",
               "Stand-in for the catalogued pair engine: this is the cross-sectional perp-only carry book, not the "
               "Binance spot / HL perp pair executor, whose two-leg hedge cannot be replayed from local daily bars."),
    SleeveSpec("WEEKEND_FADE", "Weekend gap fade (xyz)", ("strategies.hip3_weekend_gap_arb",), FID_ENGINE, False, True,
               "HIP-3 xyz weekend fade. Legacy arm = unfiltered, upgraded arm = causal stress-filtered."),
    SleeveSpec("TSMOM", "Vol-targeted trend", ("alpha.trend_vt",), FID_PROXY, False, True,
               "Daily-bar proxy of the vol-targeted time-series momentum family on the real HL coin panel."),
    SleeveSpec("XSMOM", "Cross-sectional momentum", ("strategies.crypto_factor_model",), FID_PROXY, False, True,
               "Daily-bar proxy of the cross-sectional momentum factor (30d return skipping 3d)."),
    SleeveSpec("REV", "Market-residual reversion", ("strategies.stat_arb_pca",), FID_PROXY, False, True,
               "One-factor daily-bar proxy of eigen-portfolio reversion (fade the 7d residual vs the cross-section)."),
    SleeveSpec("RESMOM", "BTC-residual momentum", ("strategies.orthogonal_factors",), FID_PROXY, True, False,
               "Retired family re-scored on the same panel for a before/after view only; the archived verdict stands."),
    SleeveSpec("FUNDDISP", "HL-ranked funding dispersion carry", ("strategies.funding_dispersion_carry",), FID_PROXY, True, False,
               "Retired family re-scored on the same panel (HL-ranked weekly carry, same weights in both arms)."),
    SleeveSpec("FUNDIR", "Funding information-ratio carry", ("strategies.funding_persistence",), FID_PROXY, True, False,
               "Retired family re-scored on the same panel (rank on 30d mean/std funding)."),
)
SPEC_BY_KEY: Mapping[str, SleeveSpec] = {s.key: s for s in SLEEVE_SPECS}


@dataclass
class SleeveRun:
    spec: SleeveSpec
    legacy: Dict[str, Decimal]
    upgraded: Dict[str, Decimal]
    legacy_2x: Optional[Dict[str, Decimal]] = None
    upgraded_2x: Optional[Dict[str, Decimal]] = None
    weights_up: Optional[Dict[str, Dict[str, Decimal]]] = None
    legacy_stops: Optional[int] = None
    upgraded_stops: Optional[int] = None
    legacy_opens: Optional[int] = None
    upgraded_opens: Optional[int] = None


def _weights_from_audit(audit: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Decimal]]:
    out: Dict[str, Dict[str, Decimal]] = {}
    for row in audit:
        # the upgraded carry arm nests its carry leg as {"c": ..., "h7": ...}; crossing uses the carry leg only
        leg = row["c"] if isinstance(row.get("c"), Mapping) else row
        d = leg.get("d")
        w = leg.get("w", {})
        if isinstance(d, str) and isinstance(w, Mapping):
            out[d] = {c: D(v) for c, v in w.items()}
    return out


def _count_opens(weights_by_date: Mapping[str, Mapping[str, Decimal]], dates: Sequence[str]) -> int:
    prev: Mapping[str, Decimal] = {}
    opens = 0
    for d in dates:
        cur = weights_by_date.get(d, {})
        for c, w in cur.items():
            if w != ZERO and prev.get(c, ZERO) == ZERO:
                opens += 1
        prev = cur
    return opens


def _restrict(series: Mapping[str, Decimal], dates: Sequence[str]) -> Dict[str, Decimal]:
    return {d: series[d] for d in dates if d in series}


@dataclass
class _EvalContext:
    dates: List[str]
    panel: mfs.CryptoCompoundPanel
    feat: _Feat
    atr: Dict[str, Any]
    btc_ma: Dict[str, Any]
    box_bp: Dict[str, Any]


def _run_arm(ctx: _EvalContext, raw: Mapping[str, Mapping[str, Decimal]], *, upgraded: bool, cost_mult: Decimal) -> Dict[str, Any]:
    return mfs.simulate_carry_with_risk_policy(
        ctx.panel,
        raw_weights_by_date=raw,
        throttle_mode="REGIME_GATE" if upgraded else "LEGACY_DD",
        stop_mode="ATR_4X" if upgraded else "FLAT_10PCT",
        cost_multiplier=cost_mult,
        eval_start=ctx.dates[0],
        eval_end=ctx.dates[-1],
        precomputed_atr=ctx.atr,
        precomputed_btc_ma=ctx.btc_ma,
        precomputed_box_bp=ctx.box_bp,
    )


def _run_all_sleeves(bundle: MarketBundle, *, include_stress: bool) -> Tuple[List[str], Dict[str, SleeveRun], _EvalContext]:
    """Run every sleeve through the repo's verified engine: legacy versus upgraded risk policy."""
    panel = bundle.panel
    assert panel is not None
    s1 = mfs.run_study_1_fused_crypto(panel)
    ser = s1["_series"]
    dates: List[str] = list(ser["full_dates"])
    feat = _Feat(panel)
    ctx = _EvalContext(
        dates=dates,
        panel=panel,
        feat=feat,
        atr={c: mfs.compute_causal_atr_pct_series(panel.dates, panel.hl_ohlc.get(c, {}), window=mfs.ATR_WINDOW) for c in panel.coins},
        btc_ma=mfs.compute_causal_ma_series(panel.dates, panel.btc_closes, window=mfs.BTC_MA200_WINDOW),
        box_bp=mfs.compute_causal_btc_stress_proxy_bp(panel.dates, panel.btc_closes),
    )
    runs: Dict[str, SleeveRun] = {}

    # CARRY_XS: the repo's own legacy-versus-upgraded carry arms (exact engine rerun)
    wl = _weights_from_audit(ser["legacy_1x"]["daily_audit"])
    wu = _weights_from_audit(ser["upgraded_1x"]["daily_audit"])
    runs["CARRY_XS"] = SleeveRun(
        spec=SPEC_BY_KEY["CARRY_XS"],
        legacy=_restrict(ser["legacy_1x"]["daily_returns"], dates),
        upgraded=_restrict(ser["upgraded_1x"]["daily_returns"], dates),
        legacy_2x=_restrict(ser["legacy_2x"]["daily_returns"], dates) if include_stress else None,
        upgraded_2x=_restrict(ser["upgraded_2x"]["daily_returns"], dates) if include_stress else None,
        weights_up=wu,
        legacy_stops=sum(ser["legacy_1x"]["daily_stop_fires"].values()),
        upgraded_stops=sum(ser["upgraded_1x"]["daily_stop_fires"].values()),
        legacy_opens=_count_opens(wl, dates),
        upgraded_opens=_count_opens(wu, dates),
    )

    # Generic daily-bar proxies, same weights in both arms (only the risk policy differs)
    for key, fn in GENERIC_SLEEVE_FNS.items():
        raw = _weekly_weights(feat, fn)
        runs[key] = _run_generic(ctx, SPEC_BY_KEY[key], raw, include_stress=include_stress)
    raw_fd = mfs.build_causal_carry_raw_weights(panel, rank_source="hl", signal_lag_days=0)
    runs["FUNDDISP"] = _run_generic(ctx, SPEC_BY_KEY["FUNDDISP"], raw_fd, include_stress=include_stress)

    # WEEKEND_FADE: the repo's own unfiltered-versus-filtered arms (needs the xyz panel)
    if bundle.xyz_panel is not None:
        s2 = mfs.run_study_2_weekend_fade(bundle.xyz_panel)
        s2s = s2["_series"]
        runs["WEEKEND_FADE"] = SleeveRun(
            spec=SPEC_BY_KEY["WEEKEND_FADE"],
            legacy=_restrict(s2s["unfiltered_1x"]["daily_returns"], dates),
            upgraded=_restrict(s2s["filtered_1x"]["daily_returns"], dates),
            legacy_2x=_restrict(s2s["unfiltered_2x"]["daily_returns"], dates) if include_stress else None,
            upgraded_2x=_restrict(s2s["filtered_2x"]["daily_returns"], dates) if include_stress else None,
            weights_up=None,
            legacy_opens=int(s2s["unfiltered_1x"]["total_legs_traded"]),
            upgraded_opens=int(s2s["filtered_1x"]["total_legs_traded"]),
        )
    return dates, runs, ctx


def _run_generic(ctx: _EvalContext, spec: SleeveSpec, raw: Mapping[str, Mapping[str, Decimal]], *, include_stress: bool) -> SleeveRun:
    leg = _run_arm(ctx, raw, upgraded=False, cost_mult=ONE)
    upg = _run_arm(ctx, raw, upgraded=True, cost_mult=ONE)
    run = SleeveRun(
        spec=spec,
        legacy=dict(leg["daily_returns"]),
        upgraded=dict(upg["daily_returns"]),
        weights_up=_weights_from_audit(upg["daily_audit"]),
        legacy_stops=sum(leg["daily_stop_fires"].values()),
        upgraded_stops=sum(upg["daily_stop_fires"].values()),
        legacy_opens=_count_opens(_weights_from_audit(leg["daily_audit"]), ctx.dates),
    )
    run.upgraded_opens = _count_opens(run.weights_up or {}, ctx.dates)
    if include_stress:
        run.legacy_2x = dict(_run_arm(ctx, raw, upgraded=False, cost_mult=TWO)["daily_returns"])
        run.upgraded_2x = dict(_run_arm(ctx, raw, upgraded=True, cost_mult=TWO)["daily_returns"])
    return run


# ---------------------------------------------------------------------------
# Statistics (exact Decimal; Sharpe/DSR/drawdown from the repo's verified metric function)
# ---------------------------------------------------------------------------


def _wf_split(dates: Sequence[str]) -> Tuple[List[str], List[str]]:
    n = len(dates)
    k = n * IS_FRACTION_NUM // IS_FRACTION_DEN
    return list(dates[:k]), list(dates[min(n, k + EMBARGO_DAYS):])


def _series_stats(dates: Sequence[str], rets: Mapping[str, Decimal]) -> Dict[str, Any]:
    """Exact metrics for the dates a series actually covers (None, never zero, when too short)."""
    ds = [d for d in dates if d in rets]
    base: Dict[str, Any] = {
        "days": len(ds), "start_date": ds[0] if ds else None, "end_date": ds[-1] if ds else None,
        "sharpe": None, "cagr_pct": None, "max_dd_pct": None, "calmar": None, "total_return_pct": None,
        "worst_day_pct": None, "t_stat": None, "psr": None, "dsr": None, "win_rate_pct": None,
        "profit_factor": None, "status": "INSUFFICIENT_DAYS",
    }
    if len(ds) < MIN_STAT_DAYS:
        return base
    m = mfs.compute_return_metrics(ds, rets)
    for key in ("sharpe", "cagr_pct", "max_dd_pct", "calmar", "total_return_pct", "worst_day_pct", "t_stat", "psr", "dsr"):
        base[key] = m[key]
    values = [rets[d] for d in ds]
    nonzero = [v for v in values if v != ZERO]
    if nonzero:
        base["win_rate_pct"] = _s(D(sum(1 for v in nonzero if v > ZERO)) * HUNDRED / D(len(nonzero)), Q2)
    gains = sum((v for v in values if v > ZERO), ZERO)
    losses = -sum((v for v in values if v < ZERO), ZERO)
    if losses > ZERO:
        base["profit_factor"] = _s(gains / losses, Q4)
    base["status"] = "OK"
    return base


def _stats_bundle(dates: Sequence[str], rets: Mapping[str, Decimal], is_dates: Sequence[str], oos_dates: Sequence[str]) -> Dict[str, Any]:
    return {
        "full": _series_stats(dates, rets),
        "in_sample": _series_stats(is_dates, rets),
        "out_of_sample": _series_stats(oos_dates, rets),
    }


def _nav_path(dates: Sequence[str], rets: Mapping[str, Decimal]) -> List[Decimal]:
    nav = HUNDRED
    out: List[Decimal] = []
    for d in dates:
        nav = max(ZERO, nav * (ONE + rets.get(d, ZERO)))
        out.append(nav)
    return out


def _dd_path(nav: Sequence[Decimal]) -> List[Decimal]:
    peak = HUNDRED
    out: List[Decimal] = []
    for v in nav:
        if v > peak:
            peak = v
        out.append((ONE - v / peak) * HUNDRED if peak > ZERO else ZERO)
    return out


# ---------------------------------------------------------------------------
# Stacked meta-portfolio (inverse-vol + BOCPD attenuation + Center Book crossing)
# ---------------------------------------------------------------------------


def _rebal_frac(coin: str) -> Decimal:
    slip = mfs.HL_SLIP_LARGE_BP if coin in mfs.LARGE_LIQUID_COINS else mfs.HL_SLIP_OTHER_BP
    return (mfs.HL_TAKER_BP + slip) / TEN_THOUSAND


@dataclass
class StackResult:
    returns: Dict[str, Decimal]
    f_series: Dict[str, Decimal]
    omega: Dict[str, Dict[str, Decimal]]
    credit: Dict[str, Decimal]
    rescale: Dict[str, Decimal]
    contrib: Dict[str, Dict[str, Decimal]]
    credit_alloc: Dict[str, Decimal]


def _stack(
    dates: Sequence[str],
    nets: Mapping[str, Mapping[str, Decimal]],
    wts: Mapping[str, Optional[Mapping[str, Mapping[str, Decimal]]]],
    *,
    use_bocpd: bool = True,
    use_crossing: bool = True,
    weighting: str = "inv_vol",
) -> StackResult:
    """Strictly causal stacked portfolio.

    Day ``i`` allocation fractions ``F_s = omega_s * f`` use only returns through day ``i-1``.
    ``return_i = sum_s F_s * net_s + crossing_credit_i - rescale_cost_i`` where
    ``crossing_credit`` = sum of per-sleeve trading costs minus the netted cost across sleeves
    (Center Book internal crossing, from the sleeves' real per-coin weights) and ``rescale_cost``
    is the netted cost of moving the book to today's allocation fractions. Sleeves without per-coin
    weights (weekend fade) take no crossing credit.
    """
    keys = sorted(nets)
    hist: Dict[str, List[Decimal]] = {k: [] for k in keys}
    g_hist: List[Decimal] = []
    f_prev_alloc: Dict[str, Decimal] = {k: ZERO for k in keys}
    w_prev: Dict[str, Mapping[str, Decimal]] = {k: {} for k in keys}
    f_now = ONE
    res = StackResult({}, {}, {}, {}, {}, {k: {} for k in keys}, {k: ZERO for k in keys})
    with localcontext(_CTX):
        for d in dates:
            avail = [k for k in keys if d in nets[k]]
            if not avail:
                continue
            omega: Dict[str, Decimal] = {}
            inv_ok = weighting == "inv_vol"
            vols: Dict[str, Decimal] = {}
            if inv_ok:
                for k in avail:
                    h = hist[k][-STACK_VOL_WINDOW:]
                    v = _std(h) if len(h) >= STACK_MIN_OBS else ZERO
                    if v <= ZERO:
                        inv_ok = False
                        break
                    vols[k] = v
            if inv_ok:
                inv = {k: ONE / v for k, v in vols.items()}
                tot = sum(inv.values(), ZERO)
                omega = {k: inv[k] / tot for k in avail}
            else:
                omega = {k: ONE / D(len(avail)) for k in avail}
            f = f_now if use_bocpd else ONE
            alloc = {k: omega.get(k, ZERO) * f for k in keys}

            gross_pre = sum((omega[k] * nets[k][d] for k in avail), ZERO)
            earn = f * gross_pre

            # Center Book crossing: per-sleeve standalone cost versus the netted cost of the same trades
            w_now: Dict[str, Mapping[str, Decimal]] = {}
            per_sleeve_cost: Dict[str, Decimal] = {}
            net_delta: Dict[str, Decimal] = {}
            for k in avail:
                wk = wts.get(k)
                if wk is None:
                    continue
                cur = wk.get(d, {})
                w_now[k] = cur
                cost_k = ZERO
                for c in set(cur) | set(w_prev[k]):
                    delta = alloc[k] * (cur.get(c, ZERO) - w_prev[k].get(c, ZERO))
                    if delta == ZERO:
                        continue
                    cost_k += _rebal_frac(c) * abs(delta)
                    net_delta[c] = net_delta.get(c, ZERO) + delta
                per_sleeve_cost[k] = cost_k
            standalone_cost = sum(per_sleeve_cost.values(), ZERO)
            netted_cost = sum((_rebal_frac(c) * abs(x) for c, x in net_delta.items()), ZERO)
            credit = (standalone_cost - netted_cost) if use_crossing else ZERO
            if credit < ZERO:
                credit = ZERO
            if credit > ZERO and standalone_cost > ZERO:
                for k, ck in per_sleeve_cost.items():
                    res.credit_alloc[k] += credit * ck / standalone_cost

            # Rescale: netted cost of moving yesterday's holdings to today's allocation fractions
            drift: Dict[str, Decimal] = {}
            for k in avail:
                if wts.get(k) is None:
                    continue
                dk = alloc[k] - f_prev_alloc[k]
                if dk == ZERO:
                    continue
                for c, w in w_prev[k].items():
                    drift[c] = drift.get(c, ZERO) + dk * w
            rescale = sum((_rebal_frac(c) * abs(x) for c, x in drift.items()), ZERO)

            res.returns[d] = earn + credit - rescale
            res.f_series[d] = f
            res.omega[d] = dict(omega)
            res.credit[d] = credit
            res.rescale[d] = rescale
            for k in avail:
                res.contrib[k][d] = alloc[k] * nets[k][d]

            # Update causal state with day i
            for k in avail:
                hist[k].append(nets[k][d])
            g_hist.append(gross_pre)
            f_prev_alloc = alloc
            for k, cur in w_now.items():
                w_prev[k] = cur
            f_now = ONE
            if use_bocpd and len(g_hist) >= CP_MIN_OBS:
                long_sd = _std(g_hist[-CP_LONG:])
                short_sd = _std(g_hist[-CP_SHORT:])
                if long_sd > ZERO:
                    p = _clamp((short_sd / long_sd - ONE) / TWO, ZERO, ONE)
                    f_now = _clamp(ONE - BOCPD_SHOCK_ATTENUATION * p, SIZE_MULT_FLOOR, SIZE_MULT_CAP)
    return res


def _equal_weight_meta(dates: Sequence[str], series: Mapping[str, Mapping[str, Decimal]]) -> Dict[str, Decimal]:
    out: Dict[str, Decimal] = {}
    for d in dates:
        vals = [series[k][d] for k in sorted(series) if d in series[k]]
        if vals:
            out[d] = _mean(vals)
    return out


def apply_collateral_overlay(daily_returns: Mapping[str, Decimal], bps_per_year: Decimal) -> Dict[str, Decimal]:
    """Add a flat daily accrual of ``bps_per_year / 365`` (the delta-neutral collateral yield overlay).

    Kept out of every ``alpha_*`` statistic; used only for ``total_with_collateral_*``.
    """
    bps = _dec(bps_per_year, lo=ZERO, hi=D("5000"))
    if bps is None:
        raise LedgerError("INVALID_COLLATERAL_OVERLAY_BPS", "must be a finite value in [0, 5000]")
    daily = bps / TEN_THOUSAND / D(ANNUAL_DAYS)
    return {d: r + daily for d, r in daily_returns.items()}


# ---------------------------------------------------------------------------
# Persisted-artifact adapters (allowlisted scalar fields only)
# ---------------------------------------------------------------------------


def _load_master_anchor(blob: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if blob is None or blob.get("schema") != "apex.master_fund_ab.v1":
        return None
    s3 = blob.get("study_3_meta")
    s1 = blob.get("study_1_summary")
    splits = blob.get("splits")
    if not isinstance(s3, Mapping) or not isinstance(splits, Mapping):
        return None

    def arm(name: str) -> Optional[Dict[str, Any]]:
        node = s3.get(name)
        if not isinstance(node, Mapping):
            return None
        out: Dict[str, Any] = {}
        for key in ("sharpe", "cagr_pct", "max_dd_pct", "calmar", "dsr", "psr", "fee_drag_bps"):
            v = _dec(node.get(key))
            out[key] = _s(v, Q4) if v is not None else None
        stops = node.get("stop_fires")
        out["stop_fires"] = stops if isinstance(stops, int) and not isinstance(stops, bool) else None
        return out

    legacy_full, upgraded_full = arm("legacy_full_1x"), arm("upgraded_full_1x")
    legacy_oos, upgraded_oos = arm("legacy_oos_1x"), arm("upgraded_oos_1x")
    if not (legacy_full and upgraded_full and legacy_oos and upgraded_oos):
        return None
    bars_passed, bars_total = s3.get("bars_passed"), s3.get("bars_total")
    delta_full = s3.get("paired_delta_full_1x")
    pbo_full, pbo_oos = _dec(s3.get("cscv_pbo_full_1x")), _dec(s3.get("cscv_pbo_oos_1x"))
    stop_cut = _dec(_get(s1, "stop_fires_reduction_pct")) if isinstance(s1, Mapping) else None
    up_dsr = _dec(upgraded_full.get("dsr"))
    overall = _label(s3.get("overall_verdict"))
    superiority = s3.get("ab_superiority_confirmed")
    promotable = bool(overall == "PASS")
    return {
        "source_artifact": "master_fund_ab.json",
        "data_provenance": PROV_MASTER,
        "data_origin": _label(blob.get("data_origin")),
        "schema": "apex.master_fund_ab.v1",
        "window": {k: _label(splits.get(k)) for k in ("dev_start", "dev_end", "oos_start", "oos_end", "full_start", "full_end")},
        "full_days": splits.get("full_days") if isinstance(splits.get("full_days"), int) else None,
        "oos_days": splits.get("oos_days") if isinstance(splits.get("oos_days"), int) else None,
        "legacy_full_1x": legacy_full,
        "upgraded_full_1x": upgraded_full,
        "legacy_oos_1x": legacy_oos,
        "upgraded_oos_1x": upgraded_oos,
        "paired_delta_full_1x": {
            k: _s(_dec(_get(delta_full, k)), Q4) for k in ("sharpe_delta", "paired_t_stat", "paired_spread_ann_bps")
        } if isinstance(delta_full, Mapping) else None,
        "cscv_pbo_full_1x": _s(pbo_full, Q4),
        "cscv_pbo_oos_1x": _s(pbo_oos, Q4),
        "stop_fires_reduction_pct": _s(stop_cut, Q2),
        "bars_passed": bars_passed if isinstance(bars_passed, int) else None,
        "bars_total": bars_total if isinstance(bars_total, int) else None,
        "ab_superiority_confirmed": superiority if isinstance(superiority, bool) else None,
        "overall_verdict": overall,
        "promotable": promotable,
        "honesty_note": (
            "ab_superiority_confirmed is a paired-delta statement (upgraded beats legacy on the same dates). "
            f"The pre-registered verdict is {overall} with {bars_passed}/{bars_total} bars passed and a firm-trial "
            f"DSR of {_s(up_dsr, Q4)}, so this stack is NOT promotable on this evidence."
        ),
    }


def _load_grand_main(blob: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if blob is None or blob.get("schema_version") != "APEX_GRAND_ALL_WAVES_MAIN_STACK_V1":
        return None
    sleeves = _get(blob, "flagship_grand_stack", "sleeves")
    if not isinstance(sleeves, Mapping):
        return None
    by_engine: Dict[str, List[Dict[str, Any]]] = {}
    for sv in sleeves.values():
        if not isinstance(sv, Mapping):
            continue
        engine = sv.get("engine_id")
        sharpe = _dec(sv.get("standalone_sharpe"))
        if not isinstance(engine, str) or not _LABEL_RE.match(engine) or sharpe is None:
            continue
        cagr = _dec(sv.get("standalone_cagr"))
        dd = _dec(sv.get("standalone_max_dd"))
        by_engine.setdefault(engine, []).append({
            "sharpe": sharpe,
            "cagr_pct": cagr * HUNDRED if cagr is not None else None,
            "max_dd_pct": dd * HUNDRED if dd is not None else None,
            "active_bars": sv.get("active_bars") if isinstance(sv.get("active_bars"), int) else None,
            "status": _label(sv.get("pruning_status")),
        })
    engines: Dict[str, Dict[str, Any]] = {}
    for engine, rows in by_engine.items():
        sh = sorted(r["sharpe"] for r in rows)
        mid = len(sh) // 2
        median = sh[mid] if len(sh) % 2 else (sh[mid - 1] + sh[mid]) / TWO
        cagrs = sorted(r["cagr_pct"] for r in rows if r["cagr_pct"] is not None)
        dds = [r["max_dd_pct"] for r in rows if r["max_dd_pct"] is not None]
        statuses: Dict[str, int] = {}
        for r in rows:
            statuses[r["status"]] = statuses.get(r["status"], 0) + 1
        engines[engine] = {
            "sleeve_count": len(rows),
            "sharpe_median": _s(median, Q4),
            "sharpe_best": _s(sh[-1], Q4),
            "sharpe_worst": _s(sh[0], Q4),
            "cagr_pct_median": _s(cagrs[len(cagrs) // 2], Q2) if cagrs else None,
            "max_dd_pct_worst": _s(max(dds), Q2) if dds else None,
            "active_bars_max": max((r["active_bars"] for r in rows if r["active_bars"] is not None), default=None),
            "pruning_status_counts": dict(sorted(statuses.items())),
        }
    metrics = _get(blob, "flagship_grand_stack", "metrics")
    three = blob.get("three_way_stacking_ab_proof")
    abp: Dict[str, Any] = {}
    if isinstance(three, Mapping):
        for name, node in three.items():
            if isinstance(node, Mapping) and _LABEL_RE.match(str(name)):
                abp[str(name)] = {
                    "sharpe": _s(_dec(node.get("sharpe")), Q4),
                    "cagr_pct": _s(_dec(node.get("cagr_pct")), Q2),
                    "max_drawdown_pct": _s(_dec(node.get("max_drawdown_pct")), Q2),
                    "eligible_sleeves": node.get("eligible_sleeves") if isinstance(node.get("eligible_sleeves"), int) else None,
                }
    dr = blob.get("date_range")
    sv_val = blob.get("statistical_validation")
    return {
        "source_artifact": "grand_main_summary.json",
        "data_provenance": PROV_PERSISTED,
        "self_declared_real_historical_data": blob.get("real_historical_market_data") is True,
        "self_declared_live_data": blob.get("is_live_data") is True,
        "window": {k: _label(dr.get(k)) if isinstance(dr.get(k), str) else None for k in ("start", "end")} if isinstance(dr, Mapping) else None,
        "sim_days": dr.get("sim_days") if isinstance(dr, Mapping) and isinstance(dr.get("sim_days"), int) else None,
        "engines": engines,
        "stack_sharpe": _s(_dec(_get(metrics, "sharpe")), Q4),
        "stack_dsr_320": _s(_dec(_get(metrics, "dsr_320")), Q4),
        "stack_max_drawdown_pct": _s(_dec(_get(metrics, "max_drawdown")) * HUNDRED if _dec(_get(metrics, "max_drawdown")) is not None else None, Q2),
        "stack_cscv_pbo": _s(_dec(_get(sv_val, "cscv_pbo", "pbo")), Q4),
        "lookahead_invariance_passed": _get(sv_val, "lookahead_invariance", "passed") is True,
        "three_way_stacking_ab": abp,
        "honesty_note": (
            "Persisted full-sample standalone numbers from the repo's own grand-stack run; not re-computed here, "
            "no out-of-sample split, and the stack-level DSR is far below the 0.90 bar."
        ),
    }


# registry id -> persisted engine ids (one engine can speak for one or two registry modules)
PERSISTED_ENGINE_TO_REGISTRY: Mapping[str, Tuple[str, ...]] = {
    "asia_breakout_intraday": ("alpha.asia_breakout",),
    "trend_vt_alpha": ("alpha.trend_vt",),
    "frama_regime_alpha": ("alpha.frama_regime",),
    "fast_hull_smc_alpha": ("alpha.fast_hull", "alpha.smc"),
    "funding_persistence_c311": ("strategies.funding_persistence",),
    "orthogonal_factors_c312": ("strategies.orthogonal_factors",),
    "spot_perp_basis_c315": ("strategies.spot_perp_basis",),
    "xyz_clientele_tug_c316": ("strategies.xyz_clientele_tug",),
    "funding_dispersion_carry_c319": ("strategies.funding_dispersion_carry",),
    "low_turnover_blend_c320": ("strategies.low_turnover_blend",),
    "legacy_upgrade_synergies_w6": ("strategies.legacy_upgrade_synergies",),
    "stat_arb_pca_w6": ("strategies.stat_arb_pca",),
    "vol_dispersion_rv_w6": ("strategies.vol_dispersion_rv",),
    "crypto_factor_model_w7": ("strategies.crypto_factor_model",),
    "macro_cross_asset_alpha_w7": ("strategies.macro_cross_asset_alpha",),
    "builder_markets_super_engine": ("strategies.builder_markets_super_engine",),
    "founder_chassis_gold_stable_arb_engine": ("strategies.founder_chassis_gold_stable_arb_engine",),
    "hlp_liquidation_oi_flow_alpha": ("strategies.hlp_liquidation_oi_flow_alpha",),
    "l2_depth_maker_mm_super_engine": ("strategies.l2_depth_maker_mm_super_engine",),
    "meme_listing_unlock_alpha": ("strategies.meme_listing_unlock_alpha",),
    "mt5_macro_fx_commodities_engine": ("strategies.mt5_macro_fx_commodities_engine",),
    "prediction_outcome_super_engine": ("strategies.prediction_outcome_super_engine",),
    "shock_seasonality_whale_twap_engine": ("strategies.shock_seasonality_whale_twap_engine",),
    "spot_basis_notices_delist_alpha": ("strategies.spot_basis_notices_delist_alpha",),
    "onchain_defi_vrp_events_engine": ("strategies.onchain_defi_vrp_events_engine",),
}

# edge id (15-venue matrix) -> registry modules it quantifies
EDGE_TO_REGISTRY: Mapping[str, Tuple[str, ...]] = {
    "HL_1H_VS_CEX_8H_FUNDING_SCHEDULE_MISMATCH": ("strategies.cross_venue_arb", "strategies.funding_mechanics"),
    "MAKER_ONLY_FUNDING_CAP_SNAPBACK": ("strategies.cross_venue_arb",),
    "HL_CANCEL_PRIORITY_VS_BINANCE_LEAD_LAG": ("strategies.lead_lag_micro_alpha",),
    "HIP3_GROWTH_MODE_AND_SPOT_2X_FEE_TIER_FARM": ("strategies.builder_markets_super_engine",),
    "SPX_DERIBIT_BOX_TO_CARRY_FINANCING_SPREAD": ("rates.usd_rate_map",),
    "DERIBIT_FRIDAY_GAMMA_PIN_AND_WING_VRP_VS_HL_PERP": ("options.vol_surface_tail_hedge",),
    "HL_XYZ_24_7_OVERNIGHT_WEEKEND_VS_CLOSED_US_CASH": ("strategies.hip3_weekend_gap_arb",),
    "UPBIT_KIMCHI_AND_CEX_LISTING_POP_BRIDGE": ("strategies.event_structural_alpha",),
    "CEX_SPOT_DELIST_FORCED_SELL_VS_HL_PERP": ("strategies.spot_basis_notices_delist_alpha",),
    "HYPEREVM_COREWRITER_DELAY_BUFFERED_ARB": ("strategies.hyperevm_arb",),
    "CROSS_CHAIN_BRIDGE_CONGESTION_INVENTORY_GAP": ("strategies.cross_chain_bridge_arb",),
    "GROUND_TRUTH_PUBLIC_FEED_VS_PREDICTION_AND_UNLOCK_PERP": (
        "ground_truth.thermal_and_onchain", "strategies.prediction_market_arb",
    ),
}


def _load_edge_matrix(blob: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if blob is None or blob.get("schema") != "apex.cross_exchange_edge_matrix.v1":
        return None
    edges = blob.get("edges")
    if not isinstance(edges, list):
        return None
    by_id: Dict[str, Dict[str, Any]] = {}
    for e in edges:
        if not isinstance(e, Mapping):
            continue
        eid = e.get("edge_id")
        if not isinstance(eid, str) or not _LABEL_RE.match(eid):
            continue
        by_id[eid] = {
            "edge_id": eid,
            "annualized_net_bps": _s(_dec(e.get("annualized_net_bps")), Q2),
            "net_edge_bps_per_event": _s(_dec(e.get("net_edge_bps")), Q2),
            "all_in_cost_bps": _s(_dec(e.get("all_in_cost_bps")), Q2),
            "verdict": _label(e.get("verdict")),
            "capital_efficiency_tier": _label(e.get("capital_efficiency_tier")),
        }
    summary = blob.get("summary")
    return {
        "source_artifact": "cross_exchange_edge_matrix.json",
        "data_provenance": PROV_SUBSYSTEM,
        "data_origin": _label(blob.get("data_origin")),
        "venue_count": blob.get("venue_count") if isinstance(blob.get("venue_count"), int) else None,
        "edge_count": len(by_id),
        "actionable_shadow_ann_net_bps": _s(_dec(_get(summary, "actionable_shadow_ann_net_bps")), Q2),
        "total_unlockable_ann_net_bps": _s(_dec(_get(summary, "total_unlockable_ann_net_bps")), Q2),
        "top_edge_id": _label(_get(summary, "top_edge_id")),
        "top_edge_ann_net_bps": _s(_dec(_get(summary, "top_edge_ann_net_bps")), Q2),
        "edges": by_id,
    }


def _load_collateral_overlay(blob: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    node = _get(blob, "engines", "collateral_stacking") if blob is not None else None
    if not isinstance(node, Mapping):
        return None
    bps = _dec(node.get("incremental_yield_boost_bps"), lo=ZERO, hi=D("5000"))
    delta = _dec(node.get("directional_delta_added"))
    if bps is None or delta is None or delta != ZERO:
        return None  # fail closed: the overlay is only valid at exactly zero directional delta
    return {
        "source_artifact": "secrets_frontier_live.json",
        "data_provenance": PROV_SUBSYSTEM,
        "incremental_yield_boost_bps_per_year": bps,
        "directional_delta_added": ZERO,
        "drift_hard_blocked": node.get("drift_hard_blocked") is True,
        "regime": _label(node.get("regime")),
        "subsystem_data_source": _label(node.get("data_source"), "NOT_STATED_BY_SUBSYSTEM"),
    }


def _load_center_book_and_pod(frontier: Optional[Dict[str, Any]], pod: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Structural subsystem measurements (cost / leverage / yield), never trading Sharpes."""
    out: List[Dict[str, Any]] = []

    def add(subsystem: str, metric: str, value: Optional[Decimal], unit: str, quantum: Decimal, source: str, data_source: str, note: str) -> None:
        if value is None:
            return
        out.append({
            "subsystem": subsystem, "metric": metric, "value": _s(value, quantum), "unit": unit,
            "source_artifact": source, "subsystem_data_source": data_source,
            "data_provenance": PROV_SUBSYSTEM, "measurement_class": "STRUCTURAL_NOT_TRADING_SHARPE",
            "is_realized_pnl": False, "note": note,
        })

    cs = _get(frontier, "engines", "collateral_stacking") if frontier is not None else None
    if isinstance(cs, Mapping):
        src = _label(cs.get("data_source"), "NOT_STATED_BY_SUBSYSTEM")
        add("collateral_stacking", "incremental_yield_boost", _dec(cs.get("incremental_yield_boost_bps")), "bps_per_year",
            Q2, "secrets_frontier_live.json", src, "Yield on posted collateral at zero added directional delta.")
        add("collateral_stacking", "directional_delta_added", _dec(cs.get("directional_delta_added")), "delta_units",
            Q4, "secrets_frontier_live.json", src, "Must be exactly zero for the overlay to be applied.")
    cb = _get(frontier, "engines", "center_book") if frontier is not None else None
    if isinstance(cb, Mapping):
        src = _label(cb.get("data_source"), "NOT_STATED_BY_SUBSYSTEM")
        add("center_book", "crossing_efficiency", _dec(cb.get("crossing_efficiency_pct")), "pct", Q2,
            "secrets_frontier_live.json", src, "Share of desired notional crossed internally on the subsystem's own inputs.")
        add("center_book", "savings_bps_crossed", _dec(cb.get("savings_bps_crossed")), "bps_of_crossed_notional", Q2,
            "secrets_frontier_live.json", src, "Fee and spread saved on crossed notional.")
    fed = _get(pod, "active_cycle", "federated_layer") if pod is not None else None
    if isinstance(fed, Mapping):
        src = _label(pod.get("data_origin") if isinstance(pod, Mapping) else None, "NOT_STATED_BY_SUBSYSTEM")
        add("composable_pod", "net_leverage_reduction", _dec(fed.get("leverage_reduction_pct")), "pct", Q2,
            "composable_pod_stack.json", src, "Gross-to-net leverage reduction from pod netting.")
        saved, standalone = _dec(fed.get("fee_spread_saved_usd")), _dec(fed.get("standalone_estimated_cost_usd"))
        if saved is not None and standalone is not None and standalone > ZERO:
            add("composable_pod", "fee_spread_savings", saved * HUNDRED / standalone, "pct", Q2,
                "composable_pod_stack.json", src, "Fee and spread saved versus standalone pod execution.")
    return out


def _load_retired_lab(blob: Optional[Dict[str, Any]], registry_ids: Sequence[str]) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Tolerant loader for ``retired_resurrection_lab.json``. Returns (by registry id, skipped entries)."""
    if blob is None or not str(blob.get("schema", "")).startswith("apex.retired_resurrection_lab"):
        return {}, 0
    container: Any = None
    for key in ("strategies", "rows", "results", "retired"):
        if key in blob:
            container = blob[key]
            break
    entries: List[Mapping[str, Any]] = []
    if isinstance(container, Mapping):
        for k, v in container.items():
            if isinstance(v, Mapping):
                entries.append({"strategy_id": k, **v})
    elif isinstance(container, list):
        entries = [e for e in container if isinstance(e, Mapping)]
    suffix_index: Dict[str, str] = {}
    for rid in registry_ids:
        suffix_index.setdefault(rid.rsplit(".", 1)[-1], rid)
    out: Dict[str, Dict[str, Any]] = {}
    skipped = 0

    def first(node: Mapping[str, Any], *keys: str) -> Any:
        for k in keys:
            if node.get(k) is not None:
                return node.get(k)
        return None

    def side(node: Any, dsr_fallback: Any = None, pbo_fallback: Any = None) -> Optional[Dict[str, Optional[Decimal]]]:
        if not isinstance(node, Mapping):
            return None
        # the Wave 34-B lab names its fields sharpe_full / sharpe_oos and keeps DSR and PBO at entry level
        got = {
            "sharpe": _dec(first(node, "sharpe", "sharpe_full")), "oos_sharpe": _dec(first(node, "oos_sharpe", "sharpe_oos")),
            "max_dd_pct": _dec(node.get("max_dd_pct")),
            "ann_return_pct": _dec(first(node, "ann_return_pct", "cagr_pct")),
            "dsr": _dec(first(node, "dsr")) if node.get("dsr") is not None else _dec(dsr_fallback),
            "pbo": _dec(first(node, "pbo")) if node.get("pbo") is not None else _dec(pbo_fallback),
            "win_rate_pct": _dec(node.get("win_rate_pct")), "profit_factor": _dec(node.get("profit_factor")),
            "trade_count": _dec(node.get("trade_count")),
        }
        return got if any(v is not None for v in got.values()) else None

    for e in entries:
        ident = e.get("strategy_id") or e.get("module") or e.get("id") or e.get("name")
        rid = None
        if isinstance(ident, str):
            rid = ident if ident in registry_ids else suffix_index.get(ident.rsplit(".", 1)[-1])
        dsr_block = e.get("dsr") if isinstance(e.get("dsr"), Mapping) else {}
        pbo_block = e.get("pbo") if isinstance(e.get("pbo"), Mapping) else {}
        before = side(e.get("before") or e.get("baseline") or e.get("legacy"), _get(dsr_block, "before", "dsr"))
        after = side(e.get("after") or e.get("upgraded") or e.get("resurrected"), _get(dsr_block, "after", "dsr"),
                     pbo_block.get("pbo"))
        lab_verdict = _label(e.get("verdict"), "")
        if rid is None or (before is None and after is None):
            if rid is not None and lab_verdict == LAB_COMPANION:
                continue  # a companion harness is linked to its re-scored core engine, not an unparseable entry
            skipped += 1
            continue
        item: Dict[str, Any] = {"before": before, "after": after}
        if lab_verdict in RETIRED_LAB_VERDICTS:
            item["lab_verdict"] = lab_verdict
            item["lab_data_origin"] = _label(e.get("data_origin"), "NOT_STATED")
            item["lab_causal_proof_ok"] = e.get("causal_proof_ok") if isinstance(e.get("causal_proof_ok"), bool) else None
        out[rid] = item
    return out, skipped


def _load_retired_lab_companions(blob: Optional[Dict[str, Any]], registry_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Companion study / paper harnesses the lab links to a re-scored core engine (no standalone P&L)."""
    if blob is None or not str(blob.get("schema", "")).startswith("apex.retired_resurrection_lab"):
        return {}
    container = blob.get("results")
    if not isinstance(container, list):
        return {}
    ids = set(registry_ids)
    out: Dict[str, Dict[str, Any]] = {}
    for e in container:
        if not isinstance(e, Mapping) or _label(e.get("verdict"), "") != LAB_COMPANION:
            continue
        rid, core = e.get("strategy_id"), e.get("linked_core_engine")
        if isinstance(rid, str) and rid in ids and isinstance(core, str) and core in ids:
            out[rid] = {"linked_core_engine": core, "evaluation_role": _label(e.get("evaluation_role"), "COMPANION_HARNESS")}
    return out


# ---------------------------------------------------------------------------
# Combined meta-strategy block
# ---------------------------------------------------------------------------


def _btc_returns(panel: mfs.CryptoCompoundPanel, dates: Sequence[str]) -> Dict[str, Decimal]:
    idx = {d: i for i, d in enumerate(panel.dates)}
    out: Dict[str, Decimal] = {}
    for d in dates:
        i = idx.get(d)
        if i is None or i == 0:
            continue
        out[d] = panel.btc_closes[d] / panel.btc_closes[panel.dates[i - 1]] - ONE
    return out


def _sample_indices(n: int, target: int, extras: Sequence[int]) -> List[int]:
    if n <= target:
        return list(range(n))
    picks = {(k * (n - 1)) // (target - 1) for k in range(target)}
    picks.update(i for i in extras if 0 <= i < n)
    return sorted(picks)


def _dec_or_none(text: Any) -> Optional[Decimal]:
    return _dec(text) if isinstance(text, str) else None


def _verdict_from_arms(
    *, base_full: Optional[Decimal], up_full: Optional[Decimal], up_oos: Optional[Decimal],
    dsr: Optional[Decimal], max_dd: Optional[Decimal], pbo: Optional[Decimal],
) -> str:
    """Rule-based, unsoftened verdict. Promotion needs the pre-registered bars, not just a good Sharpe."""
    if up_full is None:
        return "NOT_YET_BACKTESTED"
    improves = base_full is None or up_full > base_full
    bars = (
        up_oos is not None and up_oos >= BAR_OOS_SHARPE
        and dsr is not None and dsr >= BAR_DSR
        and (pbo is None or pbo <= BAR_PBO_MAX)
        and (max_dd is None or max_dd <= BAR_MAX_DD_PCT)
    )
    if improves and bars:
        return "PROMOTION_BARS_MET_PENDING_FORWARD_TEST"
    # "positive" needs the pre-registered Sharpe bar in-sample and a positive out-of-sample Sharpe; a smaller
    # Sharpe (the standard error over ~2.7 daily years is about 0.6) is reported as not material
    if improves and up_full >= BAR_OOS_SHARPE and up_oos is not None and up_oos > ZERO:
        return "UPGRADE_HELPS_POSITIVE_BUT_NOT_PROMOTABLE"
    if improves:
        return "UPGRADE_HELPS_BUT_NOT_MATERIAL"
    return "UPGRADE_DOES_NOT_HELP"


def _sh(stats: Mapping[str, Any]) -> Optional[Decimal]:
    return _dec_or_none(stats.get("sharpe"))


def _portfolio_entry(name: str, definition: str, prov: str, dates: Sequence[str], rets: Mapping[str, Decimal],
                     is_dates: Sequence[str], oos_dates: Sequence[str]) -> Dict[str, Any]:
    nav = _nav_path(dates, rets)
    return {
        "portfolio_id": name,
        "definition": definition,
        "data_provenance": prov,
        "stats": _stats_bundle(dates, rets, is_dates, oos_dates),
        "ending_nav": _s(nav[-1], Q2) if nav else None,
    }


def _build_meta_block(
    bundle: MarketBundle, dates: Sequence[str], runs: Mapping[str, SleeveRun], overlay: Optional[Dict[str, Any]],
    *, include_stress: bool, prov: str,
) -> Dict[str, Any]:
    panel = bundle.panel
    assert panel is not None
    eligible = {k: r for k, r in runs.items() if r.spec.meta_eligible}
    if len(eligible) < 2:
        return {"status": "UNAVAILABLE_FEWER_THAN_TWO_ELIGIBLE_SLEEVES", "data_provenance": PROV_NONE,
                "sleeves_included": sorted(eligible)}
    is_dates, oos_dates = _wf_split(dates)
    legacy_series = {k: r.legacy for k, r in eligible.items()}
    up_series = {k: r.upgraded for k, r in eligible.items()}
    wts = {k: r.weights_up for k, r in eligible.items()}

    legacy_meta = _equal_weight_meta(dates, legacy_series)
    standalone_meta = _equal_weight_meta(dates, up_series)
    stacked = _stack(dates, up_series, wts)
    btc = _btc_returns(panel, dates)
    btc_series = {d: btc[d] for d in dates if d in btc}

    total_series: Optional[Dict[str, Decimal]] = None
    if overlay is not None:
        total_series = apply_collateral_overlay(stacked.returns, overlay["incremental_yield_boost_bps_per_year"])

    portfolios = {
        "LEGACY_EQUAL_UNUPGRADED": _portfolio_entry(
            "LEGACY_EQUAL_UNUPGRADED",
            "Pre-Wave-26 arms of every eligible sleeve (drawdown throttle + flat 10% stop, taker costs), equal weight.",
            prov, dates, legacy_meta, is_dates, oos_dates),
        "UPGRADED_STANDALONE_META": _portfolio_entry(
            "UPGRADED_STANDALONE_META",
            "Upgraded arms (regime gate + ATR x4 stop) run independently, equal weight, no stacking.",
            prov, dates, standalone_meta, is_dates, oos_dates),
        "UPGRADED_STACKED_META_COMBINED": _portfolio_entry(
            "UPGRADED_STACKED_META_COMBINED",
            "Upgraded arms + causal inverse-volatility weights + BOCPD-style changepoint attenuation + Center Book "
            "internal crossing credit (from the sleeves' real per-coin weights) - rescale cost. ALPHA ONLY: the "
            "collateral overlay is reported separately.",
            prov, dates, stacked.returns, is_dates, oos_dates),
        "BTC_BUY_AND_HOLD": _portfolio_entry(
            "BTC_BUY_AND_HOLD", "Passive BTC close-to-close over the exact same dates (no costs).",
            prov, dates, btc_series, is_dates, oos_dates),
    }
    collateral_block: Dict[str, Any]
    if overlay is not None and total_series is not None:
        collateral_block = {
            "applied_to": "total_with_collateral_only",
            "data_provenance": PROV_SUBSYSTEM,
            "incremental_yield_boost_bps_per_year": _s(overlay["incremental_yield_boost_bps_per_year"], Q2),
            "directional_delta_added": "0",
            "subsystem_data_source": overlay["subsystem_data_source"],
            "alpha_sharpe": portfolios["UPGRADED_STACKED_META_COMBINED"]["stats"]["full"]["sharpe"],
            "total_with_collateral_sharpe": _series_stats(dates, total_series)["sharpe"],
            "total_with_collateral": _stats_bundle(dates, total_series, is_dates, oos_dates),
            "caveat": "Structural yield estimate from an offline subsystem; not realized PnL and not part of alpha.",
        }
    else:
        collateral_block = {"applied_to": "nothing", "reason": "OVERLAY_ARTIFACT_ABSENT_OR_REFUSED_FAIL_CLOSED",
                            "alpha_sharpe": portfolios["UPGRADED_STACKED_META_COMBINED"]["stats"]["full"]["sharpe"],
                            "total_with_collateral_sharpe": None}

    # PBO across structural configurations of the meta-portfolio
    ablate = {
        "1_legacy_equal": legacy_meta,
        "2_standalone_equal": standalone_meta,
        "3_stacked_full": stacked.returns,
        "4_stacked_no_bocpd": _stack(dates, up_series, wts, use_bocpd=False).returns,
        "5_stacked_no_crossing": _stack(dates, up_series, wts, use_crossing=False).returns,
        "6_stacked_equal_weights": _stack(dates, up_series, wts, weighting="equal").returns,
    }
    for key in sorted(eligible):
        ablate[f"7_{key.lower()}_upgraded_only"] = up_series[key]
    cfgs = {name: {d: ser.get(d, ZERO) for d in dates} for name, ser in ablate.items()}
    pbo_res = mfs.compute_cscv_pbo(dates, cfgs, max_splits=16)
    pbo_val = _dec_or_none(pbo_res.get("pbo"))

    # 2x cost stress
    stress: Optional[Dict[str, Any]] = None
    if include_stress and all(r.legacy_2x is not None and r.upgraded_2x is not None for r in eligible.values()):
        l2 = {k: r.legacy_2x for k, r in eligible.items()}
        u2 = {k: r.upgraded_2x for k, r in eligible.items()}
        stacked2 = _stack(dates, u2, wts)
        stress = {
            "cost_multiplier": "2",
            "note": "Sleeve arms re-simulated at 2x fees and slippage; crossing uses the 1x weight paths (approximation).",
            "legacy_equal": _series_stats(dates, _equal_weight_meta(dates, l2)),
            "upgraded_standalone": _series_stats(dates, _equal_weight_meta(dates, u2)),
            "upgraded_stacked": _series_stats(dates, stacked2.returns),
        }

    # Equity and drawdown series for the dashboard chart
    first_idx = panel.dates.index(dates[0])
    base_day = panel.dates[first_idx - 1] if first_idx > 0 else dates[0]
    navs = {
        "legacy": _nav_path(dates, legacy_meta),
        "standalone": _nav_path(dates, standalone_meta),
        "stacked": _nav_path(dates, stacked.returns),
        "btc": _nav_path(dates, btc_series),
        "total": _nav_path(dates, total_series) if total_series is not None else None,
    }
    st_dd, lg_dd = _dd_path(navs["stacked"]), _dd_path(navs["legacy"])
    st_peak_i = max(range(len(dates)), key=lambda i: st_dd[i])
    lg_peak_i = max(range(len(dates)), key=lambda i: lg_dd[i])
    picks = _sample_indices(len(dates), EQUITY_CURVE_TARGET_POINTS, (0, len(dates) - 1, st_peak_i, lg_peak_i))
    curve: List[Dict[str, Any]] = [{
        "date": base_day, "ts_utc": _iso_close_ts(base_day), "legacy_nav": "100.00", "standalone_nav": "100.00",
        "stacked_meta_nav": "100.00", "stacked_meta_total_nav": "100.00" if navs["total"] is not None else None,
        "btc_nav": "100.00", "stacked_dd_pct": "0.00", "legacy_dd_pct": "0.00",
    }]
    for i in picks:
        curve.append({
            "date": dates[i], "ts_utc": _iso_close_ts(dates[i]),
            "legacy_nav": _s(navs["legacy"][i], Q2), "standalone_nav": _s(navs["standalone"][i], Q2),
            "stacked_meta_nav": _s(navs["stacked"][i], Q2),
            "stacked_meta_total_nav": _s(navs["total"][i], Q2) if navs["total"] is not None else None,
            "btc_nav": _s(navs["btc"][i], Q2),
            "stacked_dd_pct": _s(st_dd[i], Q2), "legacy_dd_pct": _s(lg_dd[i], Q2),
        })

    attribution, effects = _attribution(dates, eligible, stacked, btc, portfolios["UPGRADED_STACKED_META_COMBINED"]["stats"]["full"])
    st_stats = portfolios["UPGRADED_STACKED_META_COMBINED"]["stats"]
    lg_stats = portfolios["LEGACY_EQUAL_UNUPGRADED"]["stats"]
    verdict = _verdict_from_arms(
        base_full=_sh(lg_stats["full"]), up_full=_sh(st_stats["full"]), up_oos=_sh(st_stats["out_of_sample"]),
        dsr=_dec_or_none(st_stats["full"]["dsr"]), max_dd=_dec_or_none(st_stats["full"]["max_dd_pct"]), pbo=pbo_val)

    flags: List[str] = []
    if prov == PROV_CI:
        flags.append("CI_DETERMINISTIC_FIXTURE_NOT_MARKET_EVIDENCE")
    dsr_v = _dec_or_none(st_stats["full"]["dsr"])
    if dsr_v is None or dsr_v < BAR_DSR:
        flags.append("STACKED_DSR_BELOW_0.90_BAR")
    if pbo_val is not None and pbo_val > BAR_PBO_MAX:
        flags.append("PBO_ABOVE_0.50_BAR")
    oos_v = _sh(st_stats["out_of_sample"])
    if oos_v is None or oos_v < BAR_OOS_SHARPE:
        flags.append("STACKED_OOS_SHARPE_BELOW_0.50_BAR")
    btc_sh, stk_sh = _sh(portfolios["BTC_BUY_AND_HOLD"]["stats"]["full"]), _sh(st_stats["full"])
    if btc_sh is not None and stk_sh is not None and stk_sh < btc_sh:
        flags.append("STACKED_SHARPE_BELOW_BTC_BUY_AND_HOLD")
    if overlay is not None and overlay["subsystem_data_source"] in ("OFFLINE_FIXTURE", "NOT_STATED_BY_SUBSYSTEM"):
        flags.append("COLLATERAL_OVERLAY_IS_OFFLINE_ESTIMATE_NOT_REALIZED_YIELD")
    if "WEEKEND_FADE" in eligible and len(eligible["WEEKEND_FADE"].upgraded) < 365:
        flags.append(f"WEEKEND_FADE_SLEEVE_HAS_ONLY_{len(eligible['WEEKEND_FADE'].upgraded)}_DAYS")
    excluded = sorted(k for k in ("CARRY_XS", "WEEKEND_FADE", "TSMOM", "XSMOM", "REV") if k not in eligible)
    if excluded:
        flags.append("SLEEVES_UNAVAILABLE_" + "_".join(excluded))

    return {
        "status": "OK",
        "data_provenance": prov,
        "scope_note": (
            "Combines only sleeves the local daily bars can evaluate. Strategies that need tick, L2, on-chain, "
            "options or external-venue data are listed as NOT_YET_BACKTESTED in strategy_rows and are not in this meta."),
        "sleeves_included": sorted(eligible),
        "window": {
            "start": dates[0], "end": dates[-1], "days": len(dates),
            "in_sample_days": len(is_dates), "embargo_days": EMBARGO_DAYS, "out_of_sample_days": len(oos_dates),
            "oos_start": oos_dates[0] if oos_dates else None,
        },
        "portfolios": portfolios,
        "headline_before_vs_after": {
            "legacy_sharpe": lg_stats["full"]["sharpe"],
            "standalone_sharpe": portfolios["UPGRADED_STANDALONE_META"]["stats"]["full"]["sharpe"],
            "stacked_alpha_sharpe": st_stats["full"]["sharpe"],
            "stacked_total_with_collateral_sharpe": collateral_block.get("total_with_collateral_sharpe"),
            "btc_buy_and_hold_sharpe": portfolios["BTC_BUY_AND_HOLD"]["stats"]["full"]["sharpe"],
            "legacy_max_dd_pct": lg_stats["full"]["max_dd_pct"],
            "stacked_max_dd_pct": st_stats["full"]["max_dd_pct"],
            "btc_max_dd_pct": portfolios["BTC_BUY_AND_HOLD"]["stats"]["full"]["max_dd_pct"],
            "legacy_oos_sharpe": lg_stats["out_of_sample"]["sharpe"],
            "stacked_oos_sharpe": st_stats["out_of_sample"]["sharpe"],
        },
        "collateral_overlay": collateral_block,
        "stacking_effects": effects,
        "cost_stress_2x": stress,
        "cscv_pbo": {"pbo": _s(pbo_val, Q4), "n_configs": len(cfgs), "n_splits": pbo_res.get("n_splits"),
                     "config_names": sorted(cfgs)},
        "performance_verdict": verdict,
        "honesty_flags": flags,
        "equity_curve": curve,
        "sleeve_attribution": attribution,
    }


def _attribution(
    dates: Sequence[str], eligible: Mapping[str, SleeveRun], stacked: StackResult, btc: Mapping[str, Decimal],
    full_stats: Mapping[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    up_series = {k: r.upgraded for k, r in eligible.items()}
    wts = {k: r.weights_up for k, r in eligible.items()}
    meta_total = sum(stacked.returns.values(), ZERO)
    full_sharpe = _dec_or_none(full_stats.get("sharpe"))
    rows: List[Dict[str, Any]] = []
    n_days = D(len(dates))
    for k in sorted(eligible):
        run = eligible[k]
        others = {j: s for j, s in up_series.items() if j != k}
        loo_sharpe: Optional[Decimal] = None
        if len(others) >= 1:
            loo = _stack(dates, others, {j: wts[j] for j in others})
            loo_sharpe = _sh(_series_stats(dates, loo.returns))
        marginal = (full_sharpe - loo_sharpe) if (full_sharpe is not None and loo_sharpe is not None) else None
        contrib = stacked.contrib[k]
        total_k = sum(contrib.values(), ZERO)
        cum, peak, max_dd = ZERO, ZERO, ZERO
        for d in dates:
            if d in contrib:
                cum += contrib[d]
                peak = max(peak, cum)
                max_dd = max(max_dd, peak - cum)
        avail = [d for d in dates if d in stacked.omega and k in stacked.omega[d]]
        avg_w = _mean([stacked.omega[d][k] for d in avail]) if avail else None
        common = [d for d in dates if d in run.upgraded and d in btc]
        corr = _corr([run.upgraded[d] for d in common], [btc[d] for d in common])
        credit_bps = stacked.credit_alloc[k] / n_days * D(ANNUAL_DAYS) * TEN_THOUSAND
        sleeve_stats = _series_stats(dates, run.upgraded)
        legacy_stats = _series_stats(dates, run.legacy)
        rows.append({
            "sleeve_key": k, "label": run.spec.label, "registry_ids": list(run.spec.registry_ids),
            "evaluation_fidelity": run.spec.fidelity,
            "avg_weight_pct": _s(avg_w * HUNDRED, Q2) if avg_w is not None else None,
            "standalone_upgraded_sharpe": sleeve_stats["sharpe"],
            "standalone_legacy_sharpe": legacy_stats["sharpe"],
            "marginal_contribution_to_meta_sharpe": _s(marginal, Q4),
            "return_contribution_pct": _s(total_k * HUNDRED / meta_total, Q2) if meta_total != ZERO else None,
            "max_dd_contribution_pct": _s(max_dd * HUNDRED, Q2),
            "crossing_fee_savings_bps_per_year": _s(credit_bps, Q2),
            "corr_to_btc": _s(corr, Q4),
            "days_active": len(contrib),
            "data_provenance": None,
        })
    credit_total = sum(stacked.credit.values(), ZERO)
    rescale_total = sum(stacked.rescale.values(), ZERO)
    sleeve_total = sum((sum(c.values(), ZERO) for c in stacked.contrib.values()), ZERO)
    err = sleeve_total + credit_total - rescale_total - meta_total
    effects = {
        "accounting": "meta_return = sum(allocation_fraction * sleeve_net_return) + crossing_credit - rescale_cost",
        "sum_sleeve_contributions_pct_pts": _s(sleeve_total * HUNDRED, Q2),
        "crossing_credit_pct_pts": _s(credit_total * HUNDRED, Q2),
        "rescale_cost_pct_pts": _s(rescale_total * HUNDRED, Q2),
        "meta_total_pct_pts": _s(meta_total * HUNDRED, Q2),
        "crossing_credit_bps_per_year": _s(credit_total / n_days * D(ANNUAL_DAYS) * TEN_THOUSAND, Q2),
        "rescale_cost_bps_per_year": _s(rescale_total / n_days * D(ANNUAL_DAYS) * TEN_THOUSAND, Q2),
        "reconciliation_error": _s(err, D("0.000000000001")),
        "reconciles": abs(err) < D("1e-12"),
        "avg_bocpd_multiplier": _s(_mean(list(stacked.f_series.values())), Q4) if stacked.f_series else None,
        "min_bocpd_multiplier": _s(min(stacked.f_series.values()), Q4) if stacked.f_series else None,
    }
    return rows, effects


# ---------------------------------------------------------------------------
# Master fund A/B reconciliation (recompute the 75/25 blend and compare to the persisted JSON)
# ---------------------------------------------------------------------------


def _reconcile_master(anchor: Optional[Dict[str, Any]], dates: Sequence[str], runs: Mapping[str, SleeveRun]) -> Optional[Dict[str, Any]]:
    if anchor is None or "CARRY_XS" not in runs or "WEEKEND_FADE" not in runs:
        return None
    carry, fade = runs["CARRY_XS"], runs["WEEKEND_FADE"]
    leg = {d: mfs.W_CRYPTO * carry.legacy.get(d, ZERO) + mfs.W_FADE * fade.legacy.get(d, ZERO) for d in dates}
    upg = {d: mfs.W_CRYPTO * carry.upgraded.get(d, ZERO) + mfs.W_FADE * fade.upgraded.get(d, ZERO) for d in dates}
    rl, ru = _series_stats(dates, leg), _series_stats(dates, upg)
    a_l, a_u = anchor["legacy_full_1x"]["sharpe"], anchor["upgraded_full_1x"]["sharpe"]
    match = rl["sharpe"] == a_l and ru["sharpe"] == a_u
    return {
        "recomputed_legacy_full_sharpe": rl["sharpe"], "anchor_legacy_full_sharpe": a_l,
        "recomputed_upgraded_full_sharpe": ru["sharpe"], "anchor_upgraded_full_sharpe": a_u,
        "matches": match,
        "status": "RECOMPUTE_MATCHES_PERSISTED_ARTIFACT" if match else "MISMATCH_DATA_OR_ENGINE_CHANGED_SINCE_ARTIFACT",
    }


# ---------------------------------------------------------------------------
# Strategy rows
# ---------------------------------------------------------------------------

_NEW_WAVE_IDS: frozenset[str] = frozenset({
    "strategies.cross_venue_arb", "strategies.liquidation_cascade", "strategies.lead_lag_micro_alpha",
    "strategies.event_structural_alpha", "strategies.peg_and_yield_arb", "alpha.lst_peg_yield_arb",
    "strategies.hyperevm_arb", "strategies.builder_markets_super_engine", "sessions.session_desk",
    "rates.usd_rate_map", "ground_truth.thermal_and_onchain", "meme_desk.copy_grad_rot",
    "meme_desk.sniper_engine", "strategies.prediction_market_arb", "liq_desk.cascade_and_radar",
})

_NEEDS_BY_DESK: Mapping[str, str] = {
    "CARRY": "dated-futures term structure, or synchronous spot and perp mid quotes for a two-leg hedge",
    "FADE_SHOCKS": "intraday shock tape and a fill model that local daily bars cannot supply",
    "MEME": "on-chain launch and wallet-cluster recordings",
    "LIQUIDATION_ORACLE": "liquidation feed, mark/oracle ticks or on-chain keeper data",
    "RATE": "options chain, box-spread or rate quotes",
    "GROUND_TRUTH": "public physical-world and on-chain feeds",
    "SESSION": "intraday session bars or MT5 tick data",
    "PREDICTION_MARKETS": "prediction-market order-book history",
    "FLOW_DISTRESS": "L2 depth, trade tape or on-chain flow data",
    "TREND": "intraday or MT5 tick bars for the instrument it actually trades",
}


def _category_for(entry: Mapping[str, Any]) -> str:
    status = entry["lifecycle_status"]
    if status == "SUPPORT_HELPER":
        return CAT_HELPER
    if status == "CLOSED_FAILED_ARCHIVED":
        return CAT_RETIRED
    if entry["strategy_id"] in _NEW_WAVE_IDS:
        return CAT_NEW
    return CAT_OLD


def _blank_row(entry: Mapping[str, Any], category: str) -> Dict[str, Any]:
    return {
        "strategy_id": entry["strategy_id"], "human_name": entry["human_name"], "desk": entry["desk"],
        "desk_name": entry["desk_name"], "category": category, "lifecycle_status": entry["lifecycle_status"],
        "data_provenance": PROV_NONE, "baseline_sharpe": None, "upgraded_sharpe": None, "sharpe_delta": None,
        "oos_sharpe": None, "ann_return_pct": None, "max_dd_pct": None, "win_rate_pct": None,
        "profit_factor": None, "trade_count": None, "dsr": None, "pbo": None,
        "live_paper_pnl_usd": None, "live_paper_return_pct": None,
        "performance_verdict": "NOT_YET_BACKTESTED", "plain_english_perf_note": "",
        "module_path": entry.get("module_path"), "evaluation_fidelity": None, "data_origin": None,
        "closed_reason": entry.get("closed_reason") or None, "evidence_sources": [], "evidence_detail": {},
    }


def _fmt(text: Optional[str], places: int = 2) -> str:
    v = _dec_or_none(text)
    return "n/a" if v is None else f"{v:+.{places}f}"


def _apply_computed(row: Dict[str, Any], run: SleeveRun, dates: Sequence[str], prov: str, origin: str,
                    is_dates: Sequence[str], oos_dates: Sequence[str]) -> None:
    leg = _stats_bundle(dates, run.legacy, is_dates, oos_dates)
    upg = _stats_bundle(dates, run.upgraded, is_dates, oos_dates)
    paired = mfs.compute_paired_delta_stats([d for d in dates if d in run.upgraded and d in run.legacy], run.upgraded, run.legacy)
    b, u = _sh(leg["full"]), _sh(upg["full"])
    row.update({
        "data_provenance": prov, "data_origin": origin, "evaluation_fidelity": run.spec.fidelity,
        "baseline_sharpe": leg["full"]["sharpe"], "upgraded_sharpe": upg["full"]["sharpe"],
        "sharpe_delta": _s(u - b, Q4) if (u is not None and b is not None) else None,
        "oos_sharpe": upg["out_of_sample"]["sharpe"], "ann_return_pct": upg["full"]["cagr_pct"],
        "max_dd_pct": upg["full"]["max_dd_pct"], "win_rate_pct": upg["full"]["win_rate_pct"],
        "profit_factor": upg["full"]["profit_factor"], "dsr": upg["full"]["dsr"],
        "trade_count": run.upgraded_opens,
    })
    row["performance_verdict"] = _verdict_from_arms(
        base_full=b, up_full=u, up_oos=_sh(upg["out_of_sample"]), dsr=_dec_or_none(upg["full"]["dsr"]),
        max_dd=_dec_or_none(upg["full"]["max_dd_pct"]), pbo=None)
    row["evidence_detail"]["computed"] = {
        "sleeve_key": run.spec.key, "legacy": leg, "upgraded": upg,
        "paired_t_stat": paired.get("t_stat") if isinstance(paired, Mapping) else None,
        "legacy_stop_fires": run.legacy_stops, "upgraded_stop_fires": run.upgraded_stops,
        "legacy_position_opens": run.legacy_opens, "upgraded_position_opens": run.upgraded_opens,
        "retired_rescored_for_before_after_only": run.spec.retired,
    }
    ci = " (deterministic CI fixture, not market evidence)" if prov == PROV_CI else ""
    stops = ""
    if run.legacy_stops is not None and run.upgraded_stops is not None:
        stops = f" Stops fired {run.legacy_stops} -> {run.upgraded_stops}."
    row["plain_english_perf_note"] = (
        f"{run.spec.plain} Daily-bar walk-forward{ci}: Sharpe {_fmt(leg['full']['sharpe'])} legacy -> "
        f"{_fmt(upg['full']['sharpe'])} upgraded (out-of-sample {_fmt(upg['out_of_sample']['sharpe'])}), max drawdown "
        f"{_fmt(leg['full']['max_dd_pct'], 1)}% -> {_fmt(upg['full']['max_dd_pct'], 1)}%, firm-trial DSR "
        f"{_fmt(upg['full']['dsr'])} versus the 0.90 bar.{stops}")
    if run.spec.fidelity == FID_PROXY:
        row["plain_english_perf_note"] += " This is a family proxy, not the registered module's own code path."
    if run.spec.caveat:
        row["plain_english_perf_note"] += " " + run.spec.caveat


def _apply_persisted(row: Dict[str, Any], agg: Mapping[str, Any], *, primary: bool) -> None:
    row["evidence_detail"]["persisted_engine_run"] = dict(agg)
    if not primary:
        return
    row["data_provenance"] = PROV_PERSISTED
    row["evaluation_fidelity"] = "PERSISTED_FULL_SAMPLE_NOT_RECOMPUTED"
    row["oos_sharpe"] = None
    row["ann_return_pct"] = agg.get("cagr_pct_median")
    row["max_dd_pct"] = agg.get("max_dd_pct_worst")
    median = _dec_or_none(agg.get("sharpe_median"))
    row["performance_verdict"] = (
        "PERSISTED_FULL_SAMPLE_POSITIVE_NOT_PROMOTABLE" if median is not None and median > ZERO
        else "PERSISTED_FULL_SAMPLE_NEGATIVE_OR_FLAT")
    count = agg.get("sleeve_count")
    row["plain_english_perf_note"] = (
        f"Persisted real-data grand-stack run, full sample, no out-of-sample split and not re-computed here: "
        f"{count} sleeve(s), median standalone Sharpe {_fmt(agg.get('sharpe_median'))} "
        f"(best {_fmt(agg.get('sharpe_best'))}, worst {_fmt(agg.get('sharpe_worst'))}), worst drawdown "
        f"{_fmt(agg.get('max_dd_pct_worst'), 1)}%. Not promotable without its own DSR and out-of-sample proof.")


def _apply_edge(row: Dict[str, Any], edge: Mapping[str, Any], matrix: Mapping[str, Any], *, primary: bool) -> None:
    detail = dict(edge)
    detail["subsystem_data_origin"] = matrix.get("data_origin")
    detail["is_realized_pnl"] = False
    row["evidence_detail"].setdefault("subsystem_edges", []).append(detail)
    if not primary:
        return
    row["data_provenance"] = PROV_SUBSYSTEM
    row["evaluation_fidelity"] = "STRUCTURAL_EDGE_ESTIMATE_NOT_TRADING_SHARPE"
    row["performance_verdict"] = "SUBSYSTEM_STRUCTURAL_EDGE_ESTIMATE_ONLY"
    row["plain_english_perf_note"] = (
        f"No trading Sharpe exists for this module. The 15-venue edge matrix models the edge "
        f"{edge['edge_id']} at {_fmt(edge['annualized_net_bps'])} bps a year net of modeled costs "
        f"(verdict {edge['verdict']}). This is a shadow model estimate, not realized PnL.")


def _apply_lab(row: Dict[str, Any], lab: Mapping[str, Any]) -> None:
    before, after = lab.get("before"), lab.get("after")

    def g(side: Optional[Mapping[str, Any]], key: str, q: Decimal = Q4) -> Optional[str]:
        return _s(side.get(key), q) if side else None

    b, a = _dec(g(before, "sharpe")), _dec(g(after, "sharpe"))
    row.update({
        "data_provenance": PROV_RETIRED, "evaluation_fidelity": "RESURRECTION_LAB_ARTIFACT",
        "baseline_sharpe": g(before, "sharpe"), "upgraded_sharpe": g(after, "sharpe"),
        "sharpe_delta": _s(a - b, Q4) if (a is not None and b is not None) else None,
        "oos_sharpe": g(after, "oos_sharpe"), "ann_return_pct": g(after, "ann_return_pct", Q2),
        "max_dd_pct": g(after, "max_dd_pct", Q2), "win_rate_pct": g(after, "win_rate_pct", Q2),
        "profit_factor": g(after, "profit_factor"), "dsr": g(after, "dsr"), "pbo": g(after, "pbo"),
        "trade_count": int(after["trade_count"]) if after and after.get("trade_count") is not None else None,
    })
    rule_verdict = _verdict_from_arms(
        base_full=b, up_full=a, up_oos=_dec_or_none(row["oos_sharpe"]), dsr=_dec_or_none(row["dsr"]),
        max_dd=_dec_or_none(row["max_dd_pct"]), pbo=_dec_or_none(row["pbo"]))
    lab_verdict = lab.get("lab_verdict")
    row["performance_verdict"] = f"RETIRED_LAB_{lab_verdict}" if lab_verdict in RETIRED_LAB_VERDICTS else rule_verdict
    detail: Dict[str, Any] = {"before_present": before is not None, "after_present": after is not None}
    if lab_verdict in RETIRED_LAB_VERDICTS:
        detail.update({"lab_verdict": lab_verdict, "ledger_rule_verdict": rule_verdict,
                       "lab_data_origin": lab.get("lab_data_origin"), "lab_causal_proof_ok": lab.get("lab_causal_proof_ok")})
    row["evidence_detail"]["retired_resurrection_lab"] = detail
    row["plain_english_perf_note"] = (
        f"Retired strategy re-run by the resurrection lab: Sharpe {_fmt(row['baseline_sharpe'])} before -> "
        f"{_fmt(row['upgraded_sharpe'])} after. The archived verdict stands until the pre-registered bars are met.")
    if lab_verdict in RETIRED_LAB_VERDICTS:
        row["plain_english_perf_note"] += (
            f" Lab verdict {lab_verdict.replace('_', ' ').lower()} (out-of-sample Sharpe {_fmt(row['oos_sharpe'])}, "
            f"DSR {row['dsr'] or 'n/a'}, PBO {row['pbo'] or 'n/a'}).")


# ---------------------------------------------------------------------------
# Wave 46-B: strategy-tab completeness. Every layer below is read-only, allowlisted and fail-closed,
# and copies only labels, booleans, integers and quantized decimals from on-disk evidence: it never
# invents a Sharpe or a P&L, and a family-level number is never presented as a module's own code path.
# ---------------------------------------------------------------------------

COMPLETENESS_WAVE = "46-B"
LAB_COMPANION = "COMPANION_HARNESS_LINKED"
RETIRED_LAB_VERDICTS: frozenset[str] = frozenset({"RESURRECTED_PASS", "PROMISING_BORDERLINE_SHADOW", "STILL_FAILED_CONFIRMED"})

VERDICT_NOT_YET = "NOT_YET_BACKTESTED"
VERDICT_AWAITING = "AWAITING_EXTERNAL_VENUE_DATA"
VERDICT_ARCHIVED = "ARCHIVED_NO_RESCORE_RECORDED_FAILURE_STANDS"
VERDICT_FAILS = "MEASURED_REAL_DATA_FAILS_BAR"
VERDICT_PASSES = "MEASURED_REAL_DATA_PASSES_BAR_FWD_PENDING"
VERDICT_MODEL = "MEASURED_MODEL_ONLY_NO_EDGE_CLAIMED"
VERDICT_SCANNER = "LIVE_SCANNER_ACTIVE_NO_PAPER_PNL"
VERDICT_BLEEDER = "LIVE_PAPER_AUTO_BLOCKED_BLEEDER"
VERDICT_ARCHIVED_RUN = "ARCHIVED_SHADOW_RUN_NO_PNL"
VERDICT_UNINIT = "UNINITIALIZED_NO_TELEMETRY_YET"
VERDICT_NO_PNL = "LIVE_PAPER_NO_PNL_REPORTED"
VERDICT_INFRA = "N/A_INFRASTRUCTURE_HELPER"

SCOPE_OWN = "OWN_MODULE_SNAPSHOT"
SCOPE_FAMILY = "FAMILY_ENGINE_SNAPSHOT"
FID_OWN_SNAPSHOT = "SEALED_OWN_ENGINE_SNAPSHOT"
FID_FAMILY_SNAPSHOT = "SEALED_FAMILY_ENGINE_SNAPSHOT"
FID_FAMILY_TAPE = "LIVE_EDGE_BOOK_FAMILY_VECTOR"
FID_SCANNER = "LIVE_SCANNER_TELEMETRY"

EC_REAL_BACKTEST = "REAL_DATA_BACKTEST"
EC_REAL_PROXY = "REAL_DATA_PROXY_DIAGNOSTIC"
EC_SHADOW = "SHADOW_DECISION_TELEMETRY"
EC_MODEL = "MODEL_OR_STRUCTURAL_ONLY"
EC_AWAITING_INPUT = "AWAITING_PUBLIC_INPUT"
EC_AWAITING_FEEDS = "BUILT_AWAITING_LIVE_FEEDS"
_AWAITING_CLASSES: frozenset[str] = frozenset({EC_AWAITING_INPUT, EC_AWAITING_FEEDS})
_PASS_RE = re.compile(r"(?:^|_)PASS(?:ES|ED)?(?:_|$)")
_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
MAX_COUNTERS = 14


@dataclass(frozen=True)
class EngineSnapshotSpec:
    key: str
    filename: str
    schema: Optional[str]   # None: schema not yet known (wave not merged here); any "apex.*" label is accepted
    producer: str           # logical engine name (never a host path)
    wave: str
    kind: str               # extractor
    seal_field: str = "snapshot_sha256"   # the field the producer seals with (Wave 46-C: solana_speed_stack uses content_sha256)


ENGINE_SNAPSHOT_SPECS: Tuple[EngineSnapshotSpec, ...] = (
    EngineSnapshotSpec("detective_file_h1_h16", "detective_file_h1_h16.json", "apex.detective_file_h1_h16.v1",
                       "detective_file_h1_h16_engine", "38", "detective"),
    EngineSnapshotSpec("missed_frontiers_f01_f08", "missed_frontiers_f01_f08.json", "apex.missed_frontiers_f01_f08.v1",
                       "missed_frontiers_f01_f08_engine", "40-B", "frontiers"),
    EngineSnapshotSpec("sweep_14c_closure", "sweep_14c_closure.json", "apex.sweep_14c_closure.v1",
                       "sweep_14c_closure_engine", "40", "generic"),
    EngineSnapshotSpec("meme_m7_m10_expansion", "meme_m7_m10_expansion.json", "apex.meme_m7_m10_expansion.v1",
                       "meme_desk.m7_m10_expansion_engine", "40", "meme_m7"),
    EngineSnapshotSpec("hl_kalman_statarb", "hl_kalman_statarb.json", "apex.hl_tradable_kalman_statarb.v1",
                       "hl_tradable_kalman_statarb", "40", "kalman"),
    EngineSnapshotSpec("prediction_weather_live_edge", "prediction_weather_live_edge.json", "apex.prediction_weather_live_edge.v1",
                       "prediction_weather_live_edge", "40", "generic"),
    EngineSnapshotSpec("frontier_ml_ensemble", "frontier_ml_ensemble.json", "apex.frontier_ml_ensemble.v1",
                       "ensemble.frontier_meta_ensemble", "41-A", "generic"),
    EngineSnapshotSpec("mt5_demo_desk", "mt5_demo_desk.json", "apex.mt5_demo_desk.v1", "mt5_demo_desk", "41", "mt5"),
    EngineSnapshotSpec("intafaced_mm_desk", "intafaced_mm_desk.json", "apex.intafaced_mm_desk.v1",
                       "desk.intafaced_mm_engine", "41", "generic"),
    EngineSnapshotSpec("cross_desk_alpha_bridge", "cross_desk_alpha_bridge.json", "apex.cross_desk_alpha_bridge.v1",
                       "cross_desk_alpha_bridge", "41", "generic"),
    EngineSnapshotSpec("liq_oracle_desk", "liq_oracle_desk.json", "apex.liq_desk.cascade_and_radar.v1",
                       "liq_desk.cascade_and_radar", "33", "liq"),
    EngineSnapshotSpec("meme_shield_desk", "meme_shield_desk.json", "apex.meme_desk.v1", "meme_desk.recorder", "33", "meme_shield"),
    EngineSnapshotSpec("solana_speed_stack", "solana_speed_stack.json", "apex.solana_speed_stack.v1",
                       "solana_speed_stack", "31", "generic", seal_field="content_sha256"),
    EngineSnapshotSpec("atomic_flash_loan_engine", "atomic_flash_loan_engine.json", "apex.atomic_flash_loan_engine.v1",
                       "atomic_flash_loan_engine", "37", "flash"),
    EngineSnapshotSpec("nextgen_zero_cap_infra_kit", "nextgen_zero_cap_infra_kit.json", "apex.nextgen_zero_cap_infra_kit.v1",
                       "nextgen_zero_cap_infra_kit", "38", "generic"),
    EngineSnapshotSpec("g1_g3_ground_truth_live", "g1_g3_ground_truth_live.json", None, "g1_g3_ground_truth_live", "44", "generic"),
    EngineSnapshotSpec("coupled_alpha_discovery_lab", "coupled_alpha_discovery_lab.json", None,
                       "coupled_alpha_discovery_lab", "44-D", "generic"),
    EngineSnapshotSpec("p02_intraday_1h_grid", "p02_intraday_1h_grid.json", None, "p02_intraday_1h_grid", "45", "generic"),
    EngineSnapshotSpec("p05_unified_event_book", "p05_unified_event_book.json", None, "p05_unified_event_book", "45", "generic"),
    EngineSnapshotSpec("p14_hl_maker_residual", "p14_hl_maker_residual.json", None, "p14_hl_maker_residual", "45", "generic"),
    EngineSnapshotSpec("master_couplings_real_data_lab", "master_couplings_real_data_lab.json", None,
                       "master_couplings_real_data_lab", "45", "generic"),
    EngineSnapshotSpec("shadow_wallet_runners", "shadow_wallet_runners.json", None, "shadow_wallet_runners", "45", "generic"),
    EngineSnapshotSpec("tomorrow_launch_manifest", "tomorrow_launch_manifest.json", None, "tomorrow_launch_manifest", "46", "generic"),
)

# (snapshot key, sub-record id or "_" for the headline record, registry module, scope)
SNAPSHOT_TO_REGISTRY: Tuple[Tuple[str, str, str, str], ...] = (
    ("missed_frontiers_f01_f08", "F07", "strategies.options_vol_surface", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F07", "strategies.rough_vol_variance_arb", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F07", "strategies.gamma_scalp_funding_arb", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F02", "strategies.microstructure_alpha", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F08", "strategies.intent_rfq_solver", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F05", "strategies.peg_and_yield_arb", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F06", "strategies.event_structural_alpha", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F04", "strategies.hip3_weekend_gap_arb", SCOPE_FAMILY),
    ("missed_frontiers_f01_f08", "F01", "strategies.cross_venue_arb", SCOPE_FAMILY),
    ("hl_kalman_statarb", "_", "strategies.kalman_ecosystem_pairs_alpha", SCOPE_FAMILY),
    ("p14_hl_maker_residual", "_", "strategies.kalman_ecosystem_pairs_alpha", SCOPE_FAMILY),
    ("mt5_demo_desk", "session_desk", "sessions.session_desk", SCOPE_FAMILY),
    ("atomic_flash_loan_engine", "_", "strategies.flashloan_master_engine", SCOPE_FAMILY),
    ("atomic_flash_loan_engine", "FL01_MULTI_DEX_ATOMIC_ARB", "strategies.flashloan_arb", SCOPE_FAMILY),
    ("atomic_flash_loan_engine", "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ", "strategies.defi_liquidation_keeper", SCOPE_FAMILY),
    ("atomic_flash_loan_engine", "SOLANA", "strategies.solana_atomic_arb", SCOPE_FAMILY),
    ("liq_oracle_desk", "_", "liq_desk.cascade_and_radar", SCOPE_OWN),
    ("liq_oracle_desk", "_", "strategies.liquidation_cascade", SCOPE_FAMILY),
    ("meme_shield_desk", "_", "meme_desk.sniper_engine", SCOPE_OWN),
    ("meme_shield_desk", "_", "meme_desk.copy_grad_rot", SCOPE_OWN),
    ("meme_m7_m10_expansion", "_", "meme_desk.m7_m10_expansion_engine", SCOPE_OWN),
    ("prediction_weather_live_edge", "_", "strategies.prediction_market_arb", SCOPE_FAMILY),
    ("detective_file_h1_h16", "H11", "strategies.index_rebalance_xyz", SCOPE_FAMILY),
    ("p02_intraday_1h_grid", "_", "alpha.intraday_breadth_engine", SCOPE_FAMILY),
    ("p05_unified_event_book", "_", "strategies.event_structural_alpha", SCOPE_FAMILY),
    ("g1_g3_ground_truth_live", "_", "ground_truth.g1_g3_public_recorders", SCOPE_OWN),
    ("g1_g3_ground_truth_live", "_", "ground_truth.thermal_and_onchain", SCOPE_FAMILY),
)

# live-marked edge book family vector -> registry modules of the same signal family (a re-implementation inside
# apex/fund/live_edge_paper_trader.py, so the tape is family evidence, never the module's own code path)
LIVE_EDGE_FAMILY_TO_REGISTRY: Mapping[str, Tuple[str, ...]] = {
    "LIQUIDATION_REBOUND": ("alpha.liquidation_cascade_rebound",),
    "HL_ORACLE_MARK_MEANREV": ("strategies.oracle_index_mark_arb",),
    "SOLANA_DEX_ATOMIC_ARB": ("strategies.solana_atomic_arb",),
    "HYPEREVM_ATOMIC_FLASH_ARB": ("strategies.flashloan_arb",),
    "KALMAN_ECOSYSTEM_PAIRS": ("strategies.kalman_ecosystem_pairs_alpha",),
    "INTRADAY_BREADTH_THRUST": ("alpha.intraday_breadth_engine",),
    "VOL_TAIL_OVERLAY": ("strategies.vol_tail_overlay",),
    "POLYMARKET_EVENT_ALPHA": ("strategies.prediction_market_arb",),
    "CROSS_VENUE_FUNDING_ARB": ("strategies.cross_venue_arb",),
    "OI_CROWDING_SQUEEZE": ("strategies.hlp_liquidation_oi_flow_alpha",),
    "VOL_DISPERSION_RV": ("strategies.vol_dispersion_rv",),
}

# a live read-only scanner that runs a registry module's own code (hyperlend_liquidation_indexer sizes every
# liquidation through defi_liquidation_keeper)
PAPER_SCANNER_TO_REGISTRY: Mapping[str, Tuple[str, ...]] = {"hyperlend_keeper": ("strategies.defi_liquidation_keeper",)}

# modules with no on-disk evidence whose faithful test needs a feed this host does not record (named honestly)
AWAITING_EXTERNAL_FEEDS: Mapping[str, str] = {
    "alpha.basis_term_structure_alpha": "a dated-futures term-structure history from a venue this host does not reach",
    "strategies.basis_term_structure": "a dated-futures term-structure history from a venue this host does not reach",
    "strategies.vol_tail_overlay": "an option-chain history; the zero-key Deribit chain recorder is still accumulating",
    "micro.hawkes_contagion_engine": "a tick-level trade tape with an L2 fill model for shock clusters",
    "alpha.lst_peg_yield_arb": "on-chain LST pool depth and redemption-queue history",
    "micro.maker_rebate_queue_engine": "L2 queue-position history with own maker fills",
    "micro.mm": "L2 book history with own maker fills and adverse-selection marks",
    "micro.orderbook_microprice_alpha": "L2 order-book history at sub-second resolution",
    "strategies.clmm_active_lp_engine": "on-chain concentrated-liquidity pool tick and fee history",
    "strategies.index_rebalance_xyz": "a public index-rebalance announcement feed (detective hole H11 is awaiting public input)",
    "strategies.twap_metaorder": "a Hyperliquid public TWAP stream history; the TWAP lifecycle recorder is still accumulating",
    "strategies.whale_vault_flow_alpha": "on-chain vault deposit and withdrawal flow history",
    "strategies.implied_funding_swap_arb": "funding-swap and rate quotes from a venue this host does not reach",
    "strategies.synthetic_parity_arb": "an option-chain and borrow-rate history for put-call parity",
    "strategies.execution_revival_challenger": "HIP-3 twin order-book history to replay its frozen execution arms",
    "meme_desk.m7_m10_expansion_engine": "live launchpad, listing and wallet-label feeds (the sealed snapshot lists them as pending)",
    "ground_truth.g1_g3_public_recorders": "its own G1 thermal and G3 grid-queue public recordings, which are still accumulating",
}
_NOT_YET_NEEDS: Mapping[str, str] = {
    "alpha.intraday_breadth_engine": "the registered P02 grid over the local 30-coin 1h lake, which has not been run",
}


def _safe_note(value: Any, max_len: int = 220) -> str:
    """ASCII one-line text that also passes the viewer-safety audit, else empty (fail closed)."""
    text = _text(value, "", max_len).replace("0x", "0 x")
    if not text or find_viewer_safety_violations({"note": text}):
        return ""
    return text


def _num_str(value: Any, quantum: Decimal = Q4) -> Optional[str]:
    v = _dec(value)
    return _s(v, quantum) if v is not None else None


def _counters(node: Any, *, keys: Optional[Sequence[str]] = None, limit: int = MAX_COUNTERS) -> Dict[str, Any]:
    """Allowlisted scalar counters: ints and booleans stay, decimals become quantized strings, text is dropped."""
    out: Dict[str, Any] = {}
    if not isinstance(node, Mapping):
        return out
    names = list(keys) if keys is not None else sorted(str(k) for k in node.keys())
    for name in names:
        if len(out) >= limit:
            break
        if not _KEY_RE.match(name) or name not in node:
            continue
        val = node[name]
        if isinstance(val, bool) or (isinstance(val, int) and not isinstance(val, bool)):
            item: Any = val
        else:
            dv = _dec(val) if isinstance(val, (Decimal, str)) else None
            if dv is None:
                continue
            item = _s(dv, Q2)
        if not find_viewer_safety_violations({name: item}):
            out[name] = item
    return out


def _record(*, evidence_class: str, real_data: bool, edge_status: Any = None, oos: Any = None, full: Any = None,
            max_dd: Any = None, causal: Any = None, title: Any = None, headline: Any = None,
            counters: Optional[Dict[str, Any]] = None, data_origin: Any = None) -> Dict[str, Any]:
    return {
        "evidence_class": evidence_class, "real_data_backtested": bool(real_data),
        "edge_status": _label(edge_status, "") or None if edge_status is not None else None,
        "oos_net_sharpe": _num_str(oos), "full_sharpe": _num_str(full), "max_dd_pct": _num_str(max_dd, Q2),
        "causal_proof_passed": causal if isinstance(causal, bool) else None,
        "title": _safe_note(title, 120) or None, "headline": _safe_note(headline, 220) or None,
        "counters": counters or {}, "data_origin": _label(data_origin, "") or None if data_origin is not None else None,
        "sharpe_basis": "OUT_OF_SAMPLE_NET" if _num_str(oos) is not None else ("FULL_SAMPLE" if _num_str(full) is not None else None),
    }


def _generic_record(obj: Mapping[str, Any]) -> Dict[str, Any]:
    summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
    verdict = obj.get("verdict") if isinstance(obj.get("verdict"), Mapping) else {}
    rdb = summ.get("real_data_backtested")
    rdc = summ.get("real_data_backtested_count")
    real = rdb is True or (isinstance(rdc, int) and not isinstance(rdc, bool) and rdc > 0)
    causal = summ.get("causal_proof_passed")
    if not isinstance(causal, bool):
        cpp = summ.get("causal_proofs_passed")
        causal = (cpp > 0) if isinstance(cpp, int) and not isinstance(cpp, bool) else None
    edge = summ.get("edge_status") if summ.get("edge_status") is not None else verdict.get("edge_status")
    oos = verdict.get("oos_net_sharpe") if verdict.get("oos_net_sharpe") is not None else summ.get("oos_net_sharpe")
    return _record(evidence_class=EC_REAL_BACKTEST if real else EC_MODEL, real_data=real, edge_status=edge, oos=oos,
                   causal=causal, headline=summ.get("honest_headline"), counters=_counters(summ),
                   data_origin=obj.get("data_origin"))


def _extract_frontiers(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    out = {"_": _generic_record(obj)}
    for rec in obj.get("frontiers") or []:
        if not isinstance(rec, Mapping) or not _LABEL_RE.match(str(rec.get("frontier_id") or "")):
            continue
        verdict = rec.get("verdict") if isinstance(rec.get("verdict"), Mapping) else {}
        real = rec.get("real_data_backtested") is True
        ec = _label(rec.get("evidence_class"), EC_MODEL)
        out[str(rec["frontier_id"])] = _record(
            evidence_class=EC_REAL_BACKTEST if real else ec, real_data=real, edge_status=verdict.get("edge_status"),
            oos=verdict.get("oos_net_sharpe"), causal=rec.get("causal_proof_passed"), title=rec.get("title"),
            counters={"premise_tested": rec.get("real_data_premise_tested") is True, "built": rec.get("built") is True},
            data_origin="LOCAL_REAL_DATA" if real else None)
    return out


def _extract_kalman(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    base = _generic_record(obj)
    basket = _get(obj, "study", "basket") or {}
    full = _get(basket, "full_dev") or {}
    oos = _get(basket, "out_of_sample") or {}
    base.update({
        "sharpe_basis": "OUT_OF_SAMPLE_NET" if isinstance(oos, Mapping) and _num_str(oos.get("sharpe")) is not None else None,
        "oos_net_sharpe": _num_str(oos.get("sharpe")) if isinstance(oos, Mapping) else None,
        "full_sharpe": _num_str(full.get("sharpe")) if isinstance(full, Mapping) else None,
        "max_dd_pct": _num_str(full.get("max_drawdown_pct"), Q2) if isinstance(full, Mapping) else None,
    })
    base["counters"] = _counters(obj.get("summary"), keys=("pairs_accepted", "pairs_rejected", "total_trades", "candidates_total"))
    return {"_": base}


def _extract_mt5(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    sd = obj.get("session_desk") if isinstance(obj.get("session_desk"), Mapping) else {}
    base = sd.get("base") if isinstance(sd.get("base"), Mapping) else {}
    variants: Dict[str, Any] = {}
    for name in ("s1_always_overnight", "s1_gated_overnight", "s2_tug_of_war"):
        node = base.get(name)
        if isinstance(node, Mapping) and _num_str(node.get("sharpe")) is not None:
            variants[f"{name}_sharpe"] = _num_str(node.get("sharpe"))
    best = max((_dec(v) for v in variants.values()), default=None)
    status = _label(sd.get("status"), "")
    real = bool(variants) and status.startswith("DEV_DIAGNOSTIC")
    kind = _text(_get(obj, "data", "kind"), "", 80)
    rec = _record(evidence_class=EC_REAL_PROXY if real else EC_MODEL, real_data=real, edge_status=None, full=best,
                  headline=f"Session-desk diagnostic ({status.replace('_', ' ').lower() or 'status not stated'}) on {kind or 'unstated data'}; "
                           f"promotion claim {_label(obj.get('promotion_claim'), 'NOT_STATED')}.",
                  counters=variants, data_origin="LOCAL_ETF_DAILY_PROXY" if real else None)
    if rec["full_sharpe"] is not None:
        rec["sharpe_basis"] = "BEST_VARIANT_FULL_SAMPLE"
    return {"_": _generic_record(obj), "session_desk": rec}


def _extract_flash(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
    top = _counters(summ.get("by_verdict"))
    top.update(_counters(summ, keys=("decision_count", "internal_errors", "drift_hard_blocked", "illegitimate_edge_refusals")))
    out = {"_": _record(evidence_class=EC_SHADOW, real_data=False, counters=top,
                        headline="Atomic flash-loan kernel shadow decisions across EVM, HyperEVM, Solana and Sui; "
                                 "every decision is a shadow verdict, none was broadcast.")}
    for group in ("by_pattern", "by_chain_family"):
        node = summ.get(group)
        if isinstance(node, Mapping):
            for sub, counts in node.items():
                if isinstance(sub, str) and _LABEL_RE.match(sub):
                    out[sub] = _record(evidence_class=EC_SHADOW, real_data=False, counters=_counters(counts),
                                       title=sub.replace("_", " ").title())
    return out


def _extract_liq(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    magnet = obj.get("o2_front_run_magnet") if isinstance(obj.get("o2_front_run_magnet"), Mapping) else {}
    veto = obj.get("coupling_11_weekend_fade_veto") if isinstance(obj.get("coupling_11_weekend_fade_veto"), Mapping) else {}
    vetoed = obj.get("o4_vetoed_tokens")
    counters = {"o2_magnet_active": magnet.get("active") is True, "weekend_fade_veto": veto.get("veto") is True,
                "o4_vetoed_tokens": len(vetoed) if isinstance(vetoed, (list, Mapping)) else 0,
                "prohibits_price_pushing": obj.get("prohibits_price_pushing") is True}
    return {"_": _record(evidence_class=EC_SHADOW, real_data=False, counters=counters,
                         headline="Liquidation cascade and manipulation-radar shadow decision for one coin; the snapshot "
                                  "states no data origin, so no real-data edge is claimed.")}


def _extract_meme_shield(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
    mods = summ.get("active_modules")
    evals = obj.get("shield_evaluations")
    counters = _counters(summ, keys=("clean_launches_passed", "factory_blacklist_count", "consecutive_losses", "killed"))
    counters["active_modules"] = len(mods) if isinstance(mods, list) else 0
    counters["shield_evaluations"] = len(evals) if isinstance(evals, list) else 0
    counters["meme_desk_live_armed"] = obj.get("meme_desk_live_armed") is True
    return {"_": _record(evidence_class=EC_SHADOW, real_data=False, counters=counters,
                         headline="Meme desk recorder ran the shield, sniper and copy modules in shadow; the snapshot states "
                                  "no data origin, so its paper SOL figure is not reported as P&L.")}


def _extract_meme_m7(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    rec = _generic_record(obj)
    summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
    pending = summ.get("pending_live_feeds_count")
    if not rec["real_data_backtested"] and isinstance(pending, int) and not isinstance(pending, bool) and pending > 0:
        rec["evidence_class"] = EC_AWAITING_FEEDS
    rec["counters"] = _counters(summ, keys=("modules_built", "causal_proofs_passed", "negative_leaky_controls_caught",
                                            "real_data_backtested_count", "pending_live_feeds_count",
                                            "local_unlock_dev_events_found", "local_listing_notices_found"))
    return {"_": rec}


def _extract_detective(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    out = {"_": _generic_record(obj)}
    holes = obj.get("holes")
    if isinstance(holes, Mapping):
        for hid, hole in holes.items():
            if not isinstance(hid, str) or not _LABEL_RE.match(hid) or not isinstance(hole, Mapping):
                continue
            status = _label(hole.get("status"), "NOT_STATED")
            metrics = _get(hole, "research", "metrics")
            awaiting = status == EC_AWAITING_INPUT or metrics is None
            out[hid] = _record(evidence_class=EC_AWAITING_INPUT if awaiting else EC_MODEL, real_data=False,
                               title=f"Detective hole {hid} ({status.replace('_', ' ').lower()})",
                               counters={"research_registered": _label(_get(hole, "research", "status"), "") == "REGISTERED"})
    return out


_EXTRACTORS: Mapping[str, Callable[[Mapping[str, Any]], Dict[str, Dict[str, Any]]]] = {
    "generic": lambda obj: {"_": _generic_record(obj)},
    "frontiers": _extract_frontiers, "kalman": _extract_kalman, "mt5": _extract_mt5, "flash": _extract_flash,
    "liq": _extract_liq, "meme_shield": _extract_meme_shield, "meme_m7": _extract_meme_m7, "detective": _extract_detective,
}


def _load_engine_snapshots(state_dir: Optional[Path], log: ArtifactLog) -> Dict[str, Dict[str, Any]]:
    """Read every allowlisted Wave 26-46 engine snapshot; keep only schema-, posture- and seal-verified ones."""
    out: Dict[str, Dict[str, Any]] = {}
    for spec in ENGINE_SNAPSHOT_SPECS:
        obj, digest = _read_state_json(state_dir, spec.filename, log, keep_tokens=True, log_success=False)
        if obj is None:
            continue
        schema = obj.get("schema")
        schema_ok = (schema == spec.schema) if spec.schema else (
            isinstance(schema, str) and schema.startswith("apex.") and bool(_LABEL_RE.match(schema)))
        if not schema_ok or obj.get("paper_shadow_only") is not True or obj.get("live_order_capable") is not False:
            log.add(spec.filename, "REFUSED_SCHEMA_OR_PAPER_POSTURE")
            continue
        if not _seal_ok(obj, spec.seal_field):
            log.add(spec.filename, "REFUSED_SEAL_NOT_VERIFIED")
            continue
        try:
            records = _EXTRACTORS[spec.kind](obj)
        except (LedgerError, ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            log.add(spec.filename, "REFUSED_UNPARSEABLE_FIELDS")
            continue
        log.add(spec.filename, "LOADED_SEAL_VERIFIED", digest)
        out[spec.key] = {"spec": spec, "schema": _label(schema), "records": records}
    return out


def _snapshot_classify(rec: Mapping[str, Any]) -> Tuple[str, str]:
    """(provenance, verdict) of one snapshot record. Unsoftened: a failing real-data verdict stays failing."""
    if rec["evidence_class"] in _AWAITING_CLASSES:
        return PROV_NONE, VERDICT_AWAITING
    if rec["real_data_backtested"]:
        status = rec.get("edge_status") or ""
        if "FAIL" in status:
            return PROV_PERSISTED, VERDICT_FAILS
        if _PASS_RE.search(status):
            return PROV_PERSISTED, VERDICT_PASSES
        sharpe = _dec_or_none(rec.get("oos_net_sharpe"))
        if sharpe is None:
            sharpe = _dec_or_none(rec.get("full_sharpe"))
        if sharpe is not None and sharpe > ZERO:
            return PROV_PERSISTED, "PERSISTED_FULL_SAMPLE_POSITIVE_NOT_PROMOTABLE"
        return PROV_PERSISTED, "PERSISTED_FULL_SAMPLE_NEGATIVE_OR_FLAT"
    return PROV_SUBSYSTEM, VERDICT_MODEL


def _apply_engine_snapshot(row: Dict[str, Any], link: Mapping[str, Any], *, primary: bool) -> Tuple[str, str]:
    rec, spec, scope, sub = link["record"], link["spec"], link["scope"], link["sub"]
    prov, verdict = _snapshot_classify(rec)
    detail = {
        "snapshot": spec.key, "artifact": spec.filename, "producer": spec.producer, "wave": spec.wave, "scope": scope,
        "sub_record": None if sub == "_" else sub, "seal_verified": True, "is_realized_pnl": False,
        "evidence_class": rec["evidence_class"], "edge_status": rec["edge_status"], "oos_net_sharpe": rec["oos_net_sharpe"],
        "full_sharpe": rec["full_sharpe"], "max_dd_pct": rec["max_dd_pct"], "real_data_backtested": rec["real_data_backtested"],
        "causal_proof_passed": rec["causal_proof_passed"], "counters": dict(rec["counters"]), "classified_as": verdict,
        "sharpe_basis": rec.get("sharpe_basis"),
    }
    row["evidence_detail"].setdefault("engine_snapshots", []).append(detail)
    if not primary:
        return prov, verdict
    own = scope == SCOPE_OWN
    row["data_provenance"] = prov
    row["performance_verdict"] = verdict
    row["evaluation_fidelity"] = FID_OWN_SNAPSHOT if own else FID_FAMILY_SNAPSHOT
    row["data_origin"] = rec.get("data_origin") or "STATE_SNAPSHOT_ORIGIN_NOT_STATED"
    if prov == PROV_PERSISTED:
        row["oos_sharpe"] = rec["oos_net_sharpe"]
        row["max_dd_pct"] = rec["max_dd_pct"]
    who = ("its own sealed engine snapshot" if own else
           f"the sealed snapshot of the sibling {spec.producer} engine of the same family (not this module's own code path)")
    where = spec.filename + ("" if sub == "_" else f" record {sub}")
    title = f" ({rec['title']})" if rec.get("title") else ""
    if prov == PROV_NONE:
        note = f"Not measurable yet: {who} ({where}{title}) records no real-data backtest."
    elif prov == PROV_PERSISTED:
        sharpe = rec["oos_net_sharpe"] if rec["oos_net_sharpe"] is not None else rec["full_sharpe"]
        basis = (rec.get("sharpe_basis") or "sharpe").replace("_", " ").lower()
        status = (rec["edge_status"] or "no pre-registered bar stated").replace("_", " ").lower()
        note = (f"Measured on real local data by {who} ({where}{title}): {basis} Sharpe {_fmt(sharpe)}, verdict {status}. "
                "Not promotable without its own registration, DSR and forward record; no P&L is claimed.")
    else:
        bits = _telemetry_phrase({"counters": rec["counters"]}, limit=5) if rec["counters"] else ""
        note = (f"Measured by {who} ({where}{title}) as a model, premise test or shadow decision run"
                f"{': ' + bits if bits else ''}. No edge, Sharpe or P&L is claimed from it.")
    if rec.get("headline") and prov != PROV_PERSISTED:
        note += " " + rec["headline"]
    row["plain_english_perf_note"] = note
    return prov, verdict


def _family_card(entry: Mapping[str, Any], book_as_of: str) -> Optional[Dict[str, Any]]:
    fam = _label(entry.get("family"), "")
    pnl = _dec(entry.get("net_pnl_usd"))
    if not fam or pnl is None:
        return None
    oc, cc = entry.get("open_count"), entry.get("closed_count")
    return {
        "family": fam, "net_paper_pnl_usd": _s(pnl, Q2), "funding_usd": _num_str(entry.get("funding_usd"), Q2),
        "open_count": oc if isinstance(oc, int) and not isinstance(oc, bool) else None,
        "closed_count": cc if isinstance(cc, int) and not isinstance(cc, bool) else None,
        "open_notional_usd": _num_str(entry.get("open_notional_usd"), Q2),
        "bandit_scale": _num_str(entry.get("bandit_scale"), Q2), "promotion_status": _label(entry.get("promotion_status"), "NOT_STATED"),
        "book": "live_edge_book", "book_as_of_utc": book_as_of, "is_real_money": False,
    }


def _apply_family_tape(row: Dict[str, Any], fam: Mapping[str, Any], *, primary: bool) -> None:
    row["evidence_detail"]["live_edge_family"] = dict(fam)
    if row["live_paper_pnl_usd"] is None:
        row["live_paper_pnl_usd"] = fam["net_paper_pnl_usd"]
    if not primary:
        return
    pnl = _dec(fam["net_paper_pnl_usd"]) or ZERO
    if fam["promotion_status"] == "THROTTLED_BLEEDER":
        verdict = VERDICT_BLEEDER
    else:
        verdict = "LIVE_PAPER_POSITIVE" if pnl > ZERO else ("LIVE_PAPER_NEGATIVE" if pnl < ZERO else "LIVE_PAPER_FLAT")
    row.update({"data_provenance": PROV_PAPER, "performance_verdict": verdict, "evaluation_fidelity": FID_FAMILY_TAPE,
                "data_origin": "LIVE_PAPER_STATE"})
    status = fam["promotion_status"].replace("_", " ").lower()
    row["plain_english_perf_note"] = (
        f"Forward paper tape of the {fam['family'].replace('_', ' ').lower()} vector in the live-marked edge book (a family "
        f"re-implementation, not this module's own code path): {fam['closed_count'] or 0} closed and {fam['open_count'] or 0} open, "
        f"net paper P&L {_fmt(fam['net_paper_pnl_usd'])} USD, bandit status {status}. Paper money only; no Sharpe is claimed "
        "from a days-long tape.")
    if verdict == VERDICT_BLEEDER:
        row["plain_english_perf_note"] += " The bandit has paused new entries for this family (auto-blocked bleeder)."


# ----------------------------------------------------------------------------- live paper-book telemetry

PAPER_TELEMETRY_SPECS: Mapping[str, Tuple[str, str]] = {
    "live_edge_book": ("paper/live_edge_book/book_state.json", "live_edge"),
    "hyperlend_keeper": ("paper/hyperlend_keeper/latest.json", "counts"),
    "solana_jito_extractor": ("paper/solana_jito_extractor/latest.json", "counts"),
    "onchain_mev": ("paper/onchain_mev/latest.json", "counts"),
    "bubblemap_alpha": ("paper/bubblemap_alpha/latest.json", "counts"),
    "edge_scanner": ("paper/edge_scanner/latest.json", "counts"),
    "xarb_engine": ("paper/xarb_engine/latest.json", "summary"),
    "max_profit_blueprint": ("paper/max_profit_blueprint/latest.json", "summary"),
    "master_all_stacks": ("paper/master_all_stacks/latest.json", "master"),
    "multi_venue_router": ("paper/multi_venue_router/latest_plan.json", "router"),
    "mev_measured": ("paper/mev_measured/sessions.json", "mev_sessions"),
    "mev_bot": ("paper/mev_bot/deploy_preflight.json", "mev_preflight"),
    "morpho_keeper": ("paper/morpho_keeper/positions_cache.run5.json", "morpho_cache"),
    "ground_truth_flows": ("paper/ground_truth_flows.json", "summary"),
}
_ROLE_OVERRIDES: Mapping[str, str] = {
    "master_all_stacks": "master all-stacks aggregator", "multi_venue_router": "multi-venue router planner",
    "ground_truth_flows": "scheduled ground-truth flow recorder", "edge_scanner": "read-only public scanner",
}
INFRA_PAPER_BOOKS: frozenset[str] = frozenset({"hygiene_audit"})
_MASTER_KEYS = ("engines_active", "engines_total", "live_edge_signals_count", "router_tickets_count",
                "router_planned_notional_usd", "router_venues_active", "prop_lab_tickets_count")
_ROUTER_KEYS = ("tickets_count", "venues_active", "total_planned_notional_usd", "rejected_count", "total_est_execution_cost_usd")
_LIVE_EDGE_KEYS = ("nav_usd", "net_pnl_usd", "return_pct", "starting_capital_usd", "extracted_profit_vault_usd",
                   "realized_pnl_usd", "unrealized_pnl_usd", "accrued_funding_usd", "total_fees_usd", "fills_total",
                   "closed_trades_count", "open_positions_count", "win_rate_pct", "active_families_count", "ticks")


def _paper_posture_ok(obj: Mapping[str, Any]) -> bool:
    if "live_order_capable" in obj and obj.get("live_order_capable") is not False:
        return False
    mode = obj.get("execution_mode")
    return mode is None or mode == EXECUTION_MODE


def _extract_paper_telemetry(kind: str, obj: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    if kind == "counts":
        counters = _counters(obj.get("counts"))
    elif kind == "summary":
        counters = _counters(obj.get("summary"))
    elif kind == "master":
        counters = _counters(obj, keys=_MASTER_KEYS)
    elif kind == "router":
        counters = _counters(obj, keys=_ROUTER_KEYS)
    elif kind == "live_edge":
        counters = _counters(obj, keys=_LIVE_EDGE_KEYS, limit=len(_LIVE_EDGE_KEYS))
    elif kind == "mev_sessions":
        sessions = [s for s in obj.get("sessions") or [] if isinstance(s, Mapping)]
        if not sessions:
            return None
        total = sum((_dec(s.get("would_capture_usd")) or ZERO for s in sessions), ZERO)
        counters = {"sessions": len(sessions),
                    "scans_ok": sum(s.get("scans_ok") for s in sessions if isinstance(s.get("scans_ok"), int)),
                    "hurdle_beat_scans": sum(s.get("hurdle_beat_scans") for s in sessions if isinstance(s.get("hurdle_beat_scans"), int)),
                    "executed": sum(s.get("executed") for s in sessions if isinstance(s.get("executed"), int)),
                    "would_capture_usd": _s(total, Q2), "any_session_armed": any(s.get("armed") is True for s in sessions)}
    elif kind == "mev_preflight":
        if obj.get("liveBroadcast") is not False:
            return None
        wl = obj.get("verifiedWhitelist")
        counters = {"artifact_compiled": obj.get("artifactCompiled") is True,
                    "launch_lock_verified": obj.get("launchLockVerified") is True,
                    "all_targets_have_bytecode": obj.get("allTargetsHaveBytecode") is True,
                    "whitelisted_targets": len(wl) if isinstance(wl, list) else 0, "live_broadcast": False}
    elif kind == "morpho_cache":
        markets, known = obj.get("markets"), obj.get("known")
        counters = {"markets_cached": len(markets) if isinstance(markets, (list, Mapping)) else 0,
                    "positions_known": len(known) if isinstance(known, (list, Mapping)) else 0}
    else:
        return None
    if not counters:
        return None
    tele: Dict[str, Any] = {"kind": kind, "counters": counters,
                            "engine_role": _label(obj.get("engine_role"), "") or None,
                            "provenance_tier": _label(obj.get("provenance_tier"), "") or None,
                            "as_of_utc": _label(obj.get("as_of_utc") or obj.get("updated_utc") or obj.get("asOfUtc"), "unknown")}
    if kind == "live_edge":
        fams = [c for c in (_family_card(e, tele["as_of_utc"]) for e in obj.get("by_family") or [] if isinstance(e, Mapping)) if c]
        tele["by_family"] = fams
    return tele


def _load_paper_telemetry(state_dir: Optional[Path], book_names: Sequence[str], log: ArtifactLog) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for name in book_names:
        spec = PAPER_TELEMETRY_SPECS.get(name)
        if spec is None:
            continue
        rel, kind = spec
        obj, _digest = _read_state_json(state_dir, rel, log, log_name=rel)
        if obj is None or not _paper_posture_ok(obj):
            continue
        try:
            tele = _extract_paper_telemetry(kind, obj)
        except (LedgerError, ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            tele = None
        if tele is not None:
            out[name] = tele
    return out


def _telemetry_phrase(tele: Mapping[str, Any], limit: int = 6) -> str:
    items = [(k, v) for k, v in tele["counters"].items() if not isinstance(v, bool)][:limit]
    flags = [k.replace("_", " ") for k, v in tele["counters"].items() if v is True][:3]
    text = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in items)
    if flags:
        text += ("; " if text else "") + ", ".join(flags)
    return text or "telemetry present"


def _paper_row(card: Mapping[str, Any], telemetry: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    name = _label(card.get("book_name"), "unnamed_book")
    pnl, ret = _dec(card.get("pnl_usd")), _dec(card.get("return_pct"))
    bucket = _label(card.get("bucket"))
    if pnl is None:
        verdict = VERDICT_NO_PNL
    elif pnl > ZERO:
        verdict = "LIVE_PAPER_POSITIVE"
    elif pnl < ZERO:
        verdict = "LIVE_PAPER_NEGATIVE"
    else:
        verdict = "LIVE_PAPER_FLAT"
    base_note = _text(card.get("plain_english_status"), "Paper book status unavailable.")
    row = {
        "strategy_id": f"paper_book.{name}", "human_name": _text(card.get("human_title"), name, 96),
        "desk": "PAPER_FLEET", "desk_name": "Live paper-book fleet", "category": CAT_PAPER,
        "lifecycle_status": bucket, "data_provenance": PROV_PAPER, "baseline_sharpe": None, "upgraded_sharpe": None,
        "sharpe_delta": None, "oos_sharpe": None, "ann_return_pct": None, "max_dd_pct": None, "win_rate_pct": None,
        "profit_factor": None, "trade_count": None, "dsr": None, "pbo": None,
        "live_paper_pnl_usd": _s(pnl, Q2), "live_paper_return_pct": _s(ret, Q2), "performance_verdict": verdict,
        "plain_english_perf_note": base_note + " Paper money only; no Sharpe is claimed from a short forward tape.",
        "module_path": None, "evaluation_fidelity": "LIVE_FORWARD_PAPER_TAPE", "data_origin": "LIVE_PAPER_STATE",
        "closed_reason": None, "evidence_sources": [PROV_PAPER], "evidence_detail": {
            "equity_usd": _s(_dec(card.get("equity_usd")), Q2), "open_positions_count": card.get("open_positions_count")
            if isinstance(card.get("open_positions_count"), int) else None,
            "last_updated_utc": _label(card.get("last_updated_utc"), "unknown"), "is_real_money": False},
    }
    if name in INFRA_PAPER_BOOKS and pnl is None:
        row.update({"data_provenance": PROV_INFRA, "performance_verdict": VERDICT_INFRA,
                    "evaluation_fidelity": "INFRA_AUDIT_SNAPSHOT_NOT_A_BOOK", "evidence_sources": [PROV_INFRA],
                    "plain_english_perf_note": base_note + " This is an infrastructure audit snapshot kept beside the paper "
                                                           "books, not a trading book; no performance is invented for it."})
        return row
    if telemetry is not None:
        row["evidence_detail"]["telemetry"] = {k: v for k, v in telemetry.items() if k != "by_family"}
        if telemetry.get("by_family") is not None:
            row["evidence_detail"]["family_count"] = len(telemetry["by_family"])
    if telemetry is not None and telemetry.get("kind") == "live_edge":
        c = telemetry["counters"]
        row["plain_english_perf_note"] = (
            f"{base_note} Live-marked paper NAV {c.get('nav_usd', 'n/a')} USD from a {c.get('starting_capital_usd', 'n/a')} USD start "
            f"(net {_fmt(c.get('net_pnl_usd'))} USD, {_fmt(c.get('return_pct'))}%), extracted profit vault "
            f"{c.get('extracted_profit_vault_usd', 'n/a')} USD (30% of each positive harvest), {c.get('fills_total', 'n/a')} fills, "
            f"win rate {c.get('win_rate_pct', 'n/a')}%, {c.get('active_families_count', 'n/a')} active families. "
            "Paper money only; no Sharpe is claimed from a short forward tape.")
    elif pnl is None and telemetry is not None:
        role = _ROLE_OVERRIDES.get(name) or (telemetry.get("engine_role") or "read-only scanner").replace("_", " ").lower()
        phrase = _telemetry_phrase(telemetry)
        if bucket in ("ACTIVE_LIVE_TICKING", "PAUSED_OR_SCHEDULED"):
            row["performance_verdict"] = VERDICT_SCANNER
            row["evaluation_fidelity"] = FID_SCANNER
            row["plain_english_perf_note"] = (
                f"{base_note} Live {role} telemetry: {phrase}. It scans, sizes or stages and keeps no paper P&L ledger, "
                "so no P&L or Sharpe is shown; any dollar figure here is a scan or plan estimate, not realized.")
        else:
            row["performance_verdict"] = VERDICT_ARCHIVED_RUN
            row["evaluation_fidelity"] = "ARCHIVED_SHADOW_RUN_TELEMETRY"
            row["plain_english_perf_note"] = (
                f"{base_note} Archived shadow or dry run telemetry: {phrase}. It never traded paper money, so no P&L is shown.")
    elif pnl is None and bucket == "UNINITIALIZED_OR_CORRUPT":
        row["performance_verdict"] = VERDICT_UNINIT
        row["plain_english_perf_note"] = base_note + " No telemetry has been written yet, so nothing is measured."
    return row


# a paper book can speak for a registry module it forward-tests
PAPER_BOOK_TO_REGISTRY: Mapping[str, Tuple[str, ...]] = {"carry_book": ("carry_exec.engine",)}


def _build_rows(
    registry: Sequence[Mapping[str, Any]], *, computed: Mapping[str, SleeveRun], dates: Sequence[str], prov: str,
    origin: str, lab: Mapping[str, Mapping[str, Any]], persisted: Optional[Mapping[str, Any]],
    edges: Optional[Mapping[str, Any]], paper_cards: Sequence[Mapping[str, Any]],
    snapshots: Optional[Mapping[str, Mapping[str, Any]]] = None,
    families: Optional[Mapping[str, Mapping[str, Any]]] = None,
    scanners: Optional[Mapping[str, Mapping[str, Any]]] = None,
    companions: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    is_dates, oos_dates = _wf_split(dates)
    snap_by_reg: Dict[str, List[Dict[str, Any]]] = {}
    for skey, sub, rid, scope in SNAPSHOT_TO_REGISTRY:
        snap = (snapshots or {}).get(skey)
        rec = snap["records"].get(sub) if snap is not None else None
        if rec is not None:
            snap_by_reg.setdefault(rid, []).append({"record": rec, "spec": snap["spec"], "scope": scope, "sub": sub})
    fam_by_reg: Dict[str, Mapping[str, Any]] = {}
    for fname, rids in LIVE_EDGE_FAMILY_TO_REGISTRY.items():
        fam = (families or {}).get(fname)
        if fam is not None:
            for rid in rids:
                fam_by_reg.setdefault(rid, fam)
    scan_by_reg: Dict[str, Tuple[str, Mapping[str, Any]]] = {}
    for book, rids in PAPER_SCANNER_TO_REGISTRY.items():
        tele = (scanners or {}).get(book)
        if tele is not None:
            for rid in rids:
                scan_by_reg.setdefault(rid, (book, tele))
    companions = companions or {}
    comp_by_reg: Dict[str, SleeveRun] = {}
    for run in computed.values():
        for rid in run.spec.registry_ids:
            comp_by_reg[rid] = run
    pers_by_reg: Dict[str, Mapping[str, Any]] = {}
    if persisted is not None:
        for engine, rids in PERSISTED_ENGINE_TO_REGISTRY.items():
            agg = persisted["engines"].get(engine)
            if agg is not None:
                for rid in rids:
                    pers_by_reg[rid] = agg
    edge_by_reg: Dict[str, List[Mapping[str, Any]]] = {}
    if edges is not None:
        for eid, rids in EDGE_TO_REGISTRY.items():
            if eid in edges["edges"]:
                for rid in rids:
                    edge_by_reg.setdefault(rid, []).append(edges["edges"][eid])
    paper_by_reg: Dict[str, Mapping[str, Any]] = {}
    for card in paper_cards:
        for rid in PAPER_BOOK_TO_REGISTRY.get(str(card.get("book_name")), ()):
            paper_by_reg[rid] = card

    rows: List[Dict[str, Any]] = []
    for entry in registry:
        rid = entry["strategy_id"]
        category = _category_for(entry)
        row = _blank_row(entry, category)
        if category == CAT_HELPER:
            row.update({
                "data_provenance": PROV_INFRA, "performance_verdict": "N/A_INFRASTRUCTURE_HELPER",
                "plain_english_perf_note": "N/A - Infrastructure/Helper. This module supports other strategies and "
                                           "has no standalone performance; no Sharpe is invented for it.",
                "evidence_sources": [PROV_INFRA],
            })
            rows.append(row)
            continue
        sources: List[str] = []
        primary_set = False
        retired = category == CAT_RETIRED
        if retired and rid in lab:
            _apply_lab(row, lab[rid])
            sources.append(PROV_RETIRED)
            primary_set = True
        if rid in comp_by_reg:
            if not primary_set:
                _apply_computed(row, comp_by_reg[rid], dates, prov, origin, is_dates, oos_dates)
                primary_set = True
            else:
                row["evidence_detail"]["computed_fallback_crosscheck"] = {
                    "sleeve_key": comp_by_reg[rid].spec.key,
                    "upgraded_sharpe": _series_stats(dates, comp_by_reg[rid].upgraded)["sharpe"]}
            sources.append(prov)
        if rid in pers_by_reg:
            was_primary = primary_set
            _apply_persisted(row, pers_by_reg[rid], primary=not primary_set)
            primary_set = True
            sources.append(PROV_PERSISTED)
            if was_primary:
                row["plain_english_perf_note"] += (
                    f" The module's own persisted full-sample run (not recomputed here) reports a median standalone "
                    f"Sharpe of {_fmt(pers_by_reg[rid].get('sharpe_median'))}; the two numbers answer different questions.")
        if rid in edge_by_reg:
            for edge in edge_by_reg[rid]:
                _apply_edge(row, edge, edges, primary=not primary_set)  # type: ignore[arg-type]
                primary_set = True
            sources.append(PROV_SUBSYSTEM)
        if rid in paper_by_reg:
            card = paper_by_reg[rid]
            row["live_paper_pnl_usd"] = _s(_dec(card.get("pnl_usd")), Q2)
            row["live_paper_return_pct"] = _s(_dec(card.get("return_pct")), Q2)
            row["evidence_detail"]["live_paper_book"] = _label(card.get("book_name"))
            sources.append(PROV_PAPER)
        if not retired:
            # Wave 46-B evidence order: real-data engine snapshot > live family paper tape > live scanner running
            # the module's own code > model / premise / shadow snapshot (an "awaiting" record only names the gap)
            links = snap_by_reg.get(rid, [])
            real_links = [lk for lk in links if lk["record"]["real_data_backtested"]]
            other_links = [lk for lk in links if not lk["record"]["real_data_backtested"]]
            for lk in real_links:
                s_prov, _v = _apply_engine_snapshot(row, lk, primary=not primary_set)
                primary_set = True
                sources.append(s_prov)
            if rid in fam_by_reg:
                _apply_family_tape(row, fam_by_reg[rid], primary=not primary_set)
                primary_set = True
                sources.append(PROV_PAPER)
            if rid in scan_by_reg:
                book, tele = scan_by_reg[rid]
                row["evidence_detail"]["live_scanner"] = {"book": book, "counters": dict(tele["counters"]),
                                                          "engine_role": tele.get("engine_role"), "is_realized_pnl": False}
                if not primary_set:
                    row.update({"data_provenance": PROV_PAPER, "performance_verdict": VERDICT_SCANNER,
                                "evaluation_fidelity": FID_SCANNER, "data_origin": "LIVE_PAPER_STATE"})
                    row["plain_english_perf_note"] = (
                        f"The live read-only {book.replace('_', ' ')} scanner runs this module's own sizing code on public "
                        f"on-chain data: {_telemetry_phrase(tele)}. It stages, it does not trade, so no P&L or Sharpe is shown.")
                    primary_set = True
                sources.append(PROV_PAPER)
            for lk in other_links:
                s_prov, _v = _apply_engine_snapshot(row, lk, primary=not primary_set)
                if s_prov != PROV_NONE:
                    sources.append(s_prov)
                primary_set = True
        if not primary_set:
            needs = _NEEDS_BY_DESK.get(entry["desk"], "data not available in local daily bars")
            reason = entry.get("closed_reason") or "see registry"
            if retired and rid in companions:
                core = companions[rid]["linked_core_engine"]
                core_lab = lab.get(core, {})
                core_verdict = core_lab.get("lab_verdict") or "NOT_LOADED"
                row.update({"performance_verdict": VERDICT_ARCHIVED, "data_provenance": PROV_RETIRED,
                            "evaluation_fidelity": "RESURRECTION_LAB_COMPANION_HARNESS"})
                row["evidence_detail"]["retired_resurrection_lab"] = {
                    "companion_of": core, "evaluation_role": companions[rid]["evaluation_role"], "core_lab_verdict": core_verdict}
                row["plain_english_perf_note"] = (
                    f"Archived companion harness ({companions[rid]['evaluation_role'].replace('_', ' ').lower()}) of {core}. "
                    f"The resurrection lab re-scored the core engine (verdict {core_verdict.replace('_', ' ').lower()}); this "
                    f"harness has no standalone P&L, so no number is shown. Recorded reason: {reason}")
                sources.append(PROV_RETIRED)
            elif retired:
                row["performance_verdict"] = VERDICT_ARCHIVED
                row["data_provenance"] = PROV_ARCHIVED
                row["plain_english_perf_note"] = (
                    "Archived after a recorded failed study; not re-scored here (no resurrection-lab result and no "
                    f"daily-bar evaluator). Honest blank, not a zero. Recorded reason: {reason}.")
                sources.append(PROV_ARCHIVED)
            elif rid in AWAITING_EXTERNAL_FEEDS:
                row["performance_verdict"] = VERDICT_AWAITING
                row["plain_english_perf_note"] = (
                    f"Built, awaiting external data. A faithful test needs {AWAITING_EXTERNAL_FEEDS[rid]}; a daily-bar "
                    "stand-in would not be this strategy, so no number is shown.")
            else:
                row["plain_english_perf_note"] = (
                    f"Not yet backtested in this ledger. A faithful test needs {_NOT_YET_NEEDS.get(rid, needs)}; a daily-bar "
                    "stand-in would not be this strategy, so no number is shown.")
        if retired and primary_set and row["performance_verdict"] != VERDICT_ARCHIVED:
            row["plain_english_perf_note"] += f" Archived reason on record: {entry.get('closed_reason') or 'see registry'}."
        if row["data_provenance"] == PROV_NONE and row["performance_verdict"] == VERDICT_AWAITING and rid in AWAITING_EXTERNAL_FEEDS:
            row["evidence_detail"]["awaiting_feed"] = AWAITING_EXTERNAL_FEEDS[rid]
            if AWAITING_EXTERNAL_FEEDS[rid] not in row["plain_english_perf_note"]:
                row["plain_english_perf_note"] = (f"Built, awaiting external data: a faithful test needs {AWAITING_EXTERNAL_FEEDS[rid]}. "
                                                  + row["plain_english_perf_note"])
        row["evidence_sources"] = sources or [PROV_NONE]
        rows.append(row)
    return rows


def _meta_rows(meta: Mapping[str, Any], anchor: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if meta.get("status") == "OK":
        prov = meta["data_provenance"]
        pf = meta["portfolios"]
        pbo = meta["cscv_pbo"]["pbo"]
        legacy_sh = _sh(pf["LEGACY_EQUAL_UNUPGRADED"]["stats"]["full"])
        names = {
            "UPGRADED_STACKED_META_COMBINED": ("meta.upgraded_stacked_meta_combined", "Combined Meta-Strategy (stacked, upgraded)"),
            "UPGRADED_STANDALONE_META": ("meta.upgraded_standalone_meta", "Upgraded sleeves, run independently"),
            "LEGACY_EQUAL_UNUPGRADED": ("meta.legacy_equal_unupgraded", "Legacy sleeves, equal weight (pre-upgrade)"),
            "BTC_BUY_AND_HOLD": ("benchmark.btc_buy_and_hold", "BTC buy-and-hold benchmark"),
        }
        for pid, (sid, human) in names.items():
            st = pf[pid]["stats"]
            row = {
                "strategy_id": sid, "human_name": human, "desk": "META", "desk_name": "Combined meta-strategy",
                "category": CAT_META, "lifecycle_status": "META_PORTFOLIO", "data_provenance": prov,
                "baseline_sharpe": pf["LEGACY_EQUAL_UNUPGRADED"]["stats"]["full"]["sharpe"] if pid != "BTC_BUY_AND_HOLD" else None,
                "upgraded_sharpe": st["full"]["sharpe"],
                "sharpe_delta": _s(_sh(st["full"]) - legacy_sh, Q4) if (pid != "BTC_BUY_AND_HOLD" and _sh(st["full"]) is not None and legacy_sh is not None) else None,
                "oos_sharpe": st["out_of_sample"]["sharpe"], "ann_return_pct": st["full"]["cagr_pct"],
                "max_dd_pct": st["full"]["max_dd_pct"], "win_rate_pct": st["full"]["win_rate_pct"],
                "profit_factor": st["full"]["profit_factor"], "trade_count": None, "dsr": st["full"]["dsr"],
                "pbo": pbo if pid == "UPGRADED_STACKED_META_COMBINED" else None,
                "live_paper_pnl_usd": None, "live_paper_return_pct": None,
                "performance_verdict": meta["performance_verdict"] if pid == "UPGRADED_STACKED_META_COMBINED" else (
                    "PASSIVE_BENCHMARK" if pid == "BTC_BUY_AND_HOLD" else "META_COMPONENT_SEE_STACKED_VERDICT"),
                "plain_english_perf_note": pf[pid]["definition"],
                "module_path": None, "evaluation_fidelity": "SLEEVE_SERIES_COMBINATION", "data_origin": None,
                "closed_reason": None, "evidence_sources": [prov], "evidence_detail": {"portfolio_id": pid},
            }
            rows.append(row)
    if anchor is not None:
        up, lg = anchor["upgraded_full_1x"], anchor["legacy_full_1x"]
        b, u = _dec_or_none(lg["sharpe"]), _dec_or_none(up["sharpe"])
        rows.append({
            "strategy_id": "master_fund.compound_legacy_vs_upgraded", "human_name": "Master Fund (75% carry + 25% weekend fade) A/B",
            "desk": "META", "desk_name": "Combined meta-strategy", "category": CAT_META,
            "lifecycle_status": "META_PORTFOLIO", "data_provenance": PROV_MASTER,
            "baseline_sharpe": lg["sharpe"], "upgraded_sharpe": up["sharpe"],
            "sharpe_delta": _s(u - b, Q4) if (u is not None and b is not None) else None,
            "oos_sharpe": anchor["upgraded_oos_1x"]["sharpe"], "ann_return_pct": up["cagr_pct"],
            "max_dd_pct": up["max_dd_pct"], "win_rate_pct": None, "profit_factor": None, "trade_count": None,
            "dsr": up["dsr"], "pbo": anchor["cscv_pbo_full_1x"], "live_paper_pnl_usd": None, "live_paper_return_pct": None,
            "performance_verdict": "AB_SUPERIORITY_CONFIRMED_BUT_BARS_FAILED" if (anchor["ab_superiority_confirmed"] and not anchor["promotable"]) else (
                "PROMOTION_BARS_MET_PENDING_FORWARD_TEST" if anchor["promotable"] else "UPGRADE_DOES_NOT_HELP"),
            "plain_english_perf_note": anchor["honesty_note"], "module_path": None,
            "evaluation_fidelity": "PERSISTED_ENGINE_ARTIFACT_VERIFIED", "data_origin": anchor["data_origin"],
            "closed_reason": None, "evidence_sources": [PROV_MASTER], "evidence_detail": {"overall_verdict": anchor["overall_verdict"]},
        })
    return rows


# ---------------------------------------------------------------------------
# Causality proof (prefix_sha256 + negative control)
# ---------------------------------------------------------------------------


def _prefix_hash(weights: Mapping[str, Mapping[str, Decimal]], upto: str) -> str:
    payload = {d: {c: str(w) for c, w in sorted(weights.get(d, {}).items())} for d in sorted(weights) if d <= upto}
    return hashlib.sha256(_canonical(payload).encode("ascii")).hexdigest()


def _series_prefix_hash(series: Mapping[str, Decimal], upto: str) -> str:
    return hashlib.sha256(_canonical({d: str(v) for d, v in sorted(series.items()) if d <= upto}).encode("ascii")).hexdigest()


def _prove_causality(bundle: MarketBundle, dates: Sequence[str], runs: Mapping[str, SleeveRun], *, include_engine_check: bool) -> Dict[str, Any]:
    panel = bundle.panel
    assert panel is not None
    # cut on a Wednesday so the Monday rebalance two days earlier sits inside the leaky control's look-ahead window
    mid = len(dates) // 2
    cut = next((d for d in dates[mid:mid + 7] if date.fromisoformat(d).weekday() == 2), dates[mid])
    future = [d for d in panel.dates if d > cut]
    if not future:
        return {"causal_invariant_holds": False, "negative_control_detects_lookahead": False, "reason": "NO_FUTURE_DATES"}
    perturbed = mfs._perturb_crypto_panel_after_cut(panel, cut)  # noqa: SLF001 - verified sibling helper
    f_base, f_pert = _Feat(panel), _Feat(perturbed)
    checks: List[Dict[str, Any]] = []
    with localcontext(_CTX):
        for name, fn in GENERIC_SLEEVE_FNS.items():
            hb = _prefix_hash(_weekly_weights(f_base, fn), cut)
            hp = _prefix_hash(_weekly_weights(f_pert, fn), cut)
            checks.append({"check": f"weights_{name}", "base_prefix_sha256": hb, "perturbed_prefix_sha256": hp, "equal": hb == hp})
        raw_b = mfs.build_causal_carry_raw_weights(panel, rank_source="hl", signal_lag_days=0)
        raw_p = mfs.build_causal_carry_raw_weights(perturbed, rank_source="hl", signal_lag_days=0)
        hb, hp = _prefix_hash(raw_b, cut), _prefix_hash(raw_p, cut)
        checks.append({"check": "weights_FUNDDISP", "base_prefix_sha256": hb, "perturbed_prefix_sha256": hp, "equal": hb == hp})

        leaky_b = _prefix_hash(_weekly_weights(f_base, _w_leaky_forward), cut)
        leaky_p = _prefix_hash(_weekly_weights(f_pert, _w_leaky_forward), cut)
        detects = leaky_b != leaky_p

        eligible = {k: r for k, r in runs.items() if r.spec.meta_eligible}
        cut_i = list(dates).index(cut)
        head = list(dates[: cut_i + 1])
        if len(eligible) >= 2:
            full = _stack(dates, {k: r.upgraded for k, r in eligible.items()}, {k: r.weights_up for k, r in eligible.items()})
            trunc = _stack(head, {k: _restrict(r.upgraded, head) for k, r in eligible.items()},
                           {k: r.weights_up for k, r in eligible.items()})
            hf, ht = _series_prefix_hash(full.returns, cut), _series_prefix_hash(trunc.returns, cut)
            checks.append({"check": "stack_prefix_truncation", "base_prefix_sha256": hf, "perturbed_prefix_sha256": ht, "equal": hf == ht})
            meta_prefix = hf
        else:
            meta_prefix = _series_prefix_hash({}, cut)

        if include_engine_check and "TSMOM" in runs:
            ctx_p = _EvalContext(
                dates=list(dates), panel=perturbed, feat=f_pert,
                atr={c: mfs.compute_causal_atr_pct_series(perturbed.dates, perturbed.hl_ohlc.get(c, {}), window=mfs.ATR_WINDOW) for c in perturbed.coins},
                btc_ma=mfs.compute_causal_ma_series(perturbed.dates, perturbed.btc_closes, window=mfs.BTC_MA200_WINDOW),
                box_bp=mfs.compute_causal_btc_stress_proxy_bp(perturbed.dates, perturbed.btc_closes))
            raw = _weekly_weights(f_pert, _w_tsmom)
            out = _run_arm(ctx_p, raw, upgraded=True, cost_mult=ONE)
            hb, hp = _series_prefix_hash(runs["TSMOM"].upgraded, cut), _series_prefix_hash(out["daily_returns"], cut)
            checks.append({"check": "engine_TSMOM_upgraded_returns", "base_prefix_sha256": hb, "perturbed_prefix_sha256": hp, "equal": hb == hp})
    holds = all(c["equal"] for c in checks)
    return {
        "method": "lookahead-shuffle of every panel row after the cut; prefix hashes must be identical",
        "cut_date": cut, "checks": checks, "check_count": len(checks),
        "negative_control": "rank on next-5-day return (lookahead) must change the prefix hash",
        "negative_control_detects_lookahead": detects,
        "causal_invariant_holds": holds and detects,
        "prefix_sha256": meta_prefix,
    }


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

ASSUMPTIONS: Tuple[str, ...] = (
    "Costs: every sleeve in both arms pays HL taker 4.5 bp plus slippage (2 bp large-liquid, 6 bp other) per side; "
    "a 2x-cost stress is reported. No maker (ALO) fill credit is taken because the repo's carry_maker24 and "
    "carry_maker_bounded studies closed failed.",
    "Legacy arm = linear 25% drawdown throttle plus flat 10% stop. Upgraded arm = BTC-MA200 and box-stress regime "
    "gate plus ATR(20) x4 stop clamped to 5-60%. Same weights, same costs; only the risk policy differs.",
    "No parameter is fitted. The 60/40 in-sample/out-of-sample split with a 5-day embargo is a reporting split only.",
    "Daily bars are labelled by open and close 24 h later; a decision at a day's close earns the next day's return "
    "and funding. Rebalances happen on Mondays UTC.",
    "Sleeves marked FAMILY_PROXY_DAILY_BARS are daily-bar implementations of a signal family, not the registered "
    "module's live code path. Retired families are re-scored for a before/after view only.",
    "Stacking accounting: meta_return = sum(allocation * sleeve_net_return) + crossing_credit - rescale_cost. "
    "Crossing credit uses the sleeves' real per-coin weights; sleeves without them (weekend fade) take none.",
    "The collateral-stacking yield is a separate overlay from an offline subsystem; it is excluded from every alpha number.",
    "Sharpe is annualised with sqrt(365). DSR uses the firm trial count (REGISTRY_TRIALS) and sd 0.91.",
)


def _engine_snapshot_evidence(snaps: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """One viewer-safe line per allowlisted engine snapshot (loaded and seal-verified, or absent)."""
    out: List[Dict[str, Any]] = []
    linked: Dict[str, List[str]] = {}
    for skey, _sub, rid, _scope in SNAPSHOT_TO_REGISTRY:
        linked.setdefault(skey, [])
        if rid not in linked[skey]:
            linked[skey].append(rid)
    for spec in ENGINE_SNAPSHOT_SPECS:
        snap = snaps.get(spec.key)
        head = snap["records"].get("_") if snap is not None else None
        out.append({
            "snapshot": spec.key, "artifact": spec.filename, "producer": spec.producer, "wave": spec.wave,
            "status": "LOADED_SEAL_VERIFIED" if snap is not None else "NOT_LOADED_SEE_SOURCE_ARTIFACTS",
            "schema": snap["schema"] if snap is not None else spec.schema,
            "record_count": len(snap["records"]) if snap is not None else 0,
            "evidence_class": head["evidence_class"] if head else None,
            "real_data_backtested": head["real_data_backtested"] if head else None,
            "headline": head["headline"] if head else None,
            "linked_registry_modules": linked.get(spec.key, []),
        })
    return out


def _completeness_summary(rows: Sequence[Mapping[str, Any]], snaps: Mapping[str, Any],
                          families: Mapping[str, Any]) -> Dict[str, Any]:
    """Wave 46-B honesty counters for the Strategy tab (how many rows are still genuinely blank, and why)."""
    def n(pred: Callable[[Mapping[str, Any]], bool]) -> int:
        return sum(1 for r in rows if pred(r))

    return {
        "wave": COMPLETENESS_WAVE,
        "not_yet_backtested_verdict_rows": n(lambda r: r["performance_verdict"] == VERDICT_NOT_YET),
        "awaiting_external_venue_data_rows": n(lambda r: r["performance_verdict"] == VERDICT_AWAITING),
        "retired_rows": n(lambda r: r["category"] == CAT_RETIRED),
        "retired_rows_labelled_not_yet_backtested": n(
            lambda r: r["category"] == CAT_RETIRED and (r["performance_verdict"] == VERDICT_NOT_YET or r["data_provenance"] == PROV_NONE)),
        "retired_rows_rescored_by_lab": n(lambda r: str(r["performance_verdict"]).startswith("RETIRED_LAB_")),
        "paper_rows_no_pnl_reported": n(lambda r: r["performance_verdict"] == VERDICT_NO_PNL),
        "paper_rows_live_scanner_telemetry": n(lambda r: r["category"] == CAT_PAPER and r["performance_verdict"] == VERDICT_SCANNER),
        "rows_with_engine_snapshot_evidence": n(lambda r: bool(r["evidence_detail"].get("engine_snapshots"))),
        "rows_primary_engine_snapshot": n(lambda r: r["evaluation_fidelity"] in (FID_OWN_SNAPSHOT, FID_FAMILY_SNAPSHOT)),
        "rows_primary_live_family_tape": n(lambda r: r["evaluation_fidelity"] == FID_FAMILY_TAPE),
        "engine_snapshots_loaded": len(snaps),
        "engine_snapshots_allowlisted": len(ENGINE_SNAPSHOT_SPECS),
        "live_edge_families_loaded": len(families),
        "note": "Counts only re-label evidence already on disk; no Sharpe or P&L is created by this layer.",
    }


def _summarize(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    by_cat: Dict[str, int] = {}
    by_prov: Dict[str, int] = {}
    by_verdict: Dict[str, int] = {}
    for r in rows:
        by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
        by_prov[r["data_provenance"]] = by_prov.get(r["data_provenance"], 0) + 1
        by_verdict[r["performance_verdict"]] = by_verdict.get(r["performance_verdict"], 0) + 1
    return {
        "row_count": len(rows),
        "by_category": dict(sorted(by_cat.items())),
        "by_data_provenance": dict(sorted(by_prov.items())),
        "by_performance_verdict": dict(sorted(by_verdict.items())),
        "rows_with_numeric_sharpe": sum(1 for r in rows if r["upgraded_sharpe"] is not None),
    }


def _fleet_summary(snap: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if snap is None:
        return {"status": "UNAVAILABLE", "data_provenance": PROV_PAPER}
    summ = snap.get("summary", {})
    cards = [c for c in snap.get("book_cards", []) if c.get("bucket") == "ACTIVE_LIVE_TICKING"]
    with_pnl = [(c, _dec(c.get("pnl_usd"))) for c in cards]
    with_pnl = [(c, p) for c, p in with_pnl if p is not None]
    best = max(with_pnl, key=lambda cp: cp[1]) if with_pnl else None
    worst = min(with_pnl, key=lambda cp: cp[1]) if with_pnl else None

    def pick(item: Optional[Tuple[Mapping[str, Any], Decimal]]) -> Optional[Dict[str, Any]]:
        if item is None:
            return None
        card, pnl = item
        return {"book_name": _label(card.get("book_name")), "pnl_usd": _s(pnl, Q2), "return_pct": _s(_dec(card.get("return_pct")), Q2)}

    return {
        "status": "OK" if snap.get("state_dir_exists") else "DEGRADED_NO_STATE_DIR",
        "data_provenance": PROV_PAPER,
        "is_real_money": False,
        "active_fleet_health": _label(snap.get("active_fleet_health")),
        "active_live_ticking_count": summ.get("active_live_ticking_count"),
        "books_discovered": summ.get("total_books_discovered"),
        "historical_archive_count": summ.get("historical_archive_count"),
        "active_books_with_equity": summ.get("active_books_with_equity"),
        "active_total_paper_equity_usd": _s(_dec(summ.get("active_equity_usd")), Q2),
        "active_combined_paper_pnl_usd": _s(_dec(summ.get("active_pnl_usd")), Q2),
        "best_active_book": pick(best),
        "worst_active_book": pick(worst),
        "note": "Paper equity and PnL only; only books that report equity or PnL are counted, none of it is real money.",
        "source_snapshot_sha256": snap.get("snapshot_sha256") if isinstance(snap.get("snapshot_sha256"), str) else None,
    }


def build_strategy_performance_ledger_snapshot(
    data_dir: Optional[Path | str] = None,
    state_dir: Optional[Path | str] = None,
    now_ms: Optional[int] = None,
    *,
    repo_root: Optional[Path | str] = None,
    include_cost_stress: bool = True,
    include_causality_proof: bool = True,
) -> Dict[str, Any]:
    """Build the sealed, viewer-safe unified performance ledger for Control Center v21.15.0.

    Read-only. ``data_dir=None`` resolves to ``<repo>/data`` and, when that directory does not exist,
    the deterministic CI fixture is used and every computed number is tagged
    ``CI_DETERMINISTIC_BENCHMARK``. ``now_ms=None`` reads the wall clock once.
    """
    if now_ms is not None and (isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 1):
        raise LedgerError("INVALID_NOW_MS", "now_ms must be a positive int of UTC epoch milliseconds")
    as_of_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
    root = Path(repo_root) if repo_root is not None else _default_repo_root()
    state_path = Path(state_dir) if state_dir is not None else root / "state"
    state_for_artifacts = state_path if state_path.is_dir() else None
    now_dt = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=as_of_ms)

    with localcontext(_CTX):
        log = ArtifactLog()
        bundle = _load_market_panel(data_dir)
        master_blob = _read_artifact(state_for_artifacts, "master_fund_ab", log)
        lab_blob = _read_artifact(state_for_artifacts, "retired_lab", log)
        grand_blob = _read_artifact(state_for_artifacts, "grand_main", log)
        edge_blob = _read_artifact(state_for_artifacts, "edge_matrix", log)
        pod_blob = _read_artifact(state_for_artifacts, "composable_pod", log)
        frontier_blob = _read_artifact(state_for_artifacts, "frontier", log)

        registry = build_universal_strategy_registry(root)
        reg_ids = [e["strategy_id"] for e in registry]
        anchor = _load_master_anchor(master_blob)
        grand = _load_grand_main(grand_blob)
        edges = _load_edge_matrix(edge_blob)
        lab, lab_skipped = _load_retired_lab(lab_blob, reg_ids)
        companions = _load_retired_lab_companions(lab_blob, reg_ids)
        engine_snaps = _load_engine_snapshots(state_for_artifacts, log)
        overlay = _load_collateral_overlay(frontier_blob)
        subsystem = _load_center_book_and_pod(frontier_blob, pod_blob)
        if edges is not None:
            subsystem.append({
                "subsystem": "venue_edge_matrix", "metric": "actionable_shadow_annualized_net",
                "value": edges["actionable_shadow_ann_net_bps"], "unit": "bps_per_year",
                "source_artifact": "cross_exchange_edge_matrix.json", "subsystem_data_source": edges["data_origin"],
                "data_provenance": PROV_SUBSYSTEM, "measurement_class": "STRUCTURAL_NOT_TRADING_SHARPE",
                "is_realized_pnl": False, "note": "Sum of shadow-model edge estimates the matrix marks actionable."})
            subsystem.append({
                "subsystem": "venue_edge_matrix", "metric": "total_unlockable_annualized_net",
                "value": edges["total_unlockable_ann_net_bps"], "unit": "bps_per_year",
                "source_artifact": "cross_exchange_edge_matrix.json", "subsystem_data_source": edges["data_origin"],
                "data_provenance": PROV_SUBSYSTEM, "measurement_class": "STRUCTURAL_NOT_TRADING_SHARPE",
                "is_realized_pnl": False, "note": "Includes edges that still wait on account or venue setup."})

        paper_snap = build_paper_book_health_snapshot(state_path, now_utc=now_dt)  # PermissionError propagates (mainnet/testnet)
        paper_cards = [c for c in paper_snap.get("book_cards", []) if isinstance(c, Mapping)]
        paper_tele = _load_paper_telemetry(
            state_for_artifacts, sorted({_label(c.get("book_name"), "") for c in paper_cards} - {""}), log)
        families = {f["family"]: f for f in (paper_tele.get("live_edge_book") or {}).get("by_family", [])}

        prov = PROV_CI if bundle.data_origin == ORIGIN_CI else PROV_REAL
        dates: List[str] = []
        runs: Dict[str, SleeveRun] = {}
        meta: Dict[str, Any]
        causality: Dict[str, Any]
        reconcile: Optional[Dict[str, Any]] = None
        if bundle.panel is not None:
            dates, runs, _ctx = _run_all_sleeves(bundle, include_stress=include_cost_stress)
            meta = _build_meta_block(bundle, dates, runs, overlay, include_stress=include_cost_stress, prov=prov)
            reconcile = _reconcile_master(anchor, dates, runs) if bundle.data_origin == ORIGIN_LOCAL else None
            causality = (_prove_causality(bundle, dates, runs, include_engine_check=True)
                         if include_causality_proof else {"status": "SKIPPED_BY_CALLER", "causal_invariant_holds": None})
            attribution = meta.get("sleeve_attribution", [])
            for a in attribution:
                a["data_provenance"] = prov
        else:
            meta = {"status": "UNAVAILABLE_FAIL_CLOSED", "data_provenance": PROV_NONE,
                    "reason": "Local data directory exists but a causal daily panel could not be built.",
                    "sleeves_included": []}
            causality = {"status": "NOT_RUN_NO_PANEL", "causal_invariant_holds": None}

        rows = _build_rows(
            registry, computed=runs, dates=dates, prov=prov, origin=bundle.data_origin, lab=lab,
            persisted=grand, edges=edges, paper_cards=paper_cards, snapshots=engine_snaps, families=families,
            scanners=paper_tele, companions=companions)
        meta_rows = _meta_rows(meta, anchor)
        paper_rows = [_paper_row(c, paper_tele.get(_label(c.get("book_name"), ""))) for c in paper_cards]
        all_rows = meta_rows + rows + paper_rows
        ids = [r["strategy_id"] for r in all_rows]
        if len(set(ids)) != len(ids):
            raise LedgerError("DUPLICATE_STRATEGY_ID", "strategy_rows must have unique strategy_id values")

        if anchor is not None:
            anchor = dict(anchor)
            anchor["recompute_reconciliation"] = reconcile

        snapshot: Dict[str, Any] = {
            "schema": SCHEMA,
            "wave": WAVE,
            "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "viewer_safe": True,
            "as_of_ms": as_of_ms,
            "as_of_source": "EXPLICIT_NOW_MS" if now_ms is not None else "WALL_CLOCK_READ_ONCE",
            "data_origin": bundle.data_origin,
            "data_origin_notes": list(bundle.notes),
            "data_provenance_tags": list(DATA_PROVENANCE_TAGS),
            "assumptions": list(ASSUMPTIONS),
            "registry_summary": {
                "total_modules": len(registry),
                "by_status": summarize_registry(registry)["by_status"],
            },
            "summary": _summarize(all_rows),
            "meta_strategy_combined": meta,
            "equity_curve": meta.get("equity_curve", []),
            "sleeve_attribution": meta.get("sleeve_attribution", []),
            "master_fund_ab_anchor": anchor,
            "live_paper_fleet_summary": _fleet_summary(paper_snap),
            "subsystem_measurements": subsystem,
            "grand_stack_reference": ({k: v for k, v in grand.items() if k != "engines"} | {"engine_count": len(grand["engines"])})
            if grand is not None else None,
            "retired_lab": {"entries_loaded": len(lab), "entries_skipped_unparseable": lab_skipped,
                            "status": "LOADED" if lab else "ABSENT_FALLBACK_COMPUTED_WHERE_POSSIBLE"},
            "source_artifacts": log.entries,
            "causality_proof": causality,
            "engine_snapshot_evidence": _engine_snapshot_evidence(engine_snaps),
            "completeness_summary": _completeness_summary(all_rows, engine_snaps, families),
            "strategy_rows": all_rows,
        }
        violations = find_viewer_safety_violations(snapshot)
        if violations:
            raise LedgerError("VIEWER_SAFETY_VIOLATION", ", ".join(violations[:10]))
        snapshot["snapshot_sha256"] = _sha256_obj(snapshot)
    return snapshot


def verify_ledger_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Constant-time seal check plus viewer-safety re-audit (False on any tamper or schema mismatch)."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    digest = snapshot.get("snapshot_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    if find_viewer_safety_violations(snapshot):
        return False
    unsigned = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = _sha256_obj(unsigned)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.strategy_performance_ledger",
        description="APEX Wave 34-C unified strategy and combined meta-strategy performance ledger (paper-shadow only)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the sealed viewer-safe snapshot")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--now-ms", type=int, default=None, help="explicit UTC epoch ms (default: read the clock once)")
    args = parser.parse_args(argv)
    snap = build_strategy_performance_ledger_snapshot(args.data_dir, args.state_dir, args.now_ms)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, allow_nan=False))
        return 0
    meta = snap["meta_strategy_combined"]
    print(f"APEX strategy performance ledger ({snap['schema']}) | CC v{snap['target_control_center_version']} | origin {snap['data_origin']}")
    print(f"  rows: {snap['summary']['row_count']} | by category: {snap['summary']['by_category']}")
    if meta.get("status") == "OK":
        h = meta["headline_before_vs_after"]
        print(f"  meta Sharpe: legacy {h['legacy_sharpe']} | standalone {h['standalone_sharpe']} | "
              f"stacked alpha {h['stacked_alpha_sharpe']} | BTC {h['btc_buy_and_hold_sharpe']}")
        print(f"  verdict: {meta['performance_verdict']} | flags: {meta['honesty_flags']}")
    print(f"  causality holds: {snap['causality_proof'].get('causal_invariant_holds')}")
    print(f"  snapshot_sha256: {snap['snapshot_sha256']}")
    return 0


__all__ = [
    "PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "EXECUTION_MODE", "SCHEMA", "TARGET_CONTROL_CENTER_VERSION",
    "DATA_PROVENANCE_TAGS", "LedgerError", "apply_collateral_overlay",
    "build_strategy_performance_ledger_snapshot", "verify_ledger_snapshot",
]


if __name__ == "__main__":
    raise SystemExit(main())
