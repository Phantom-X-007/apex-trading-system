"""O4 manipulation radar alert writer: the producer the order gate's self-defence rule has been waiting for (Track C, Pure Lane A).

Why: `apex/live/order_gate.py` already reads a manipulation alert (`APEX_MANIPULATION_ALERT_PATH`, at most 30 s old) and
blocks OPENING orders on every token it lists, but nothing wrote that file, so the section 11 O4 self-defence rule ("never
hold size in an HL market under attack") was off in every runner. This module computes the alerts from public Hyperliquid
data and writes them in exactly the schema the gate reads. It never imports `apex.live`, never signs, never orders.

Where it writes (the owner's arming act)
  * SHADOW by default: `state/paper/o4_manipulation_alert.json`. No runner reads this path unless the owner points
    `APEX_MANIPULATION_ALERT_PATH` at it, so a shadow run changes nothing on the order path.
  * LIVE target (the path the gate reads) only when BOTH are present: the explicit `arm_live=True` / `--arm-live` switch AND
    the environment variable `APEX_O4_ALERT_WRITER_ARM` set to the exact phrase `WRITE_LIVE_O4_ALERT`. The target is
    `--live-path` or, failing that, the gate's own `APEX_MANIPULATION_ALERT_PATH`. Arming is refused with fixture data.
  * Consequence the owner accepts by arming: the gate fails CLOSED on a missing, stale (> 30 s) or malformed file (every
    opening order is blocked with APEX_MANIPULATION_ALERT_INVALID; reductions still pass). So the writer must keep running
    (`--loop`, default every 10 s) for as long as a runner has the path set. A failed poll never writes the live file: it
    goes stale and the gate holds new risk, which is the intended fail mode.

What the gate does with it (read from order_gate.py, not changed here)
  * Reads `now_ms` (int, epoch ms; must satisfy -60 s <= gate_now - now_ms <= 30 s) and `o4_vetoed_tokens` (list of
    non-empty, already-stripped strings, upper-cased by the gate). Other keys are allowed if every number is finite and no
    key repeats. A token in the list blocks only orders that are not reduce-only and do not reduce the position; reductions
    are never blocked. An empty list is a fresh CLEAR snapshot.
  * This writer sets `now_ms` to the OLDEST receipt time of the inputs that decided the snapshot (PC clock, the same clock as
    the gate's cycle time), so the gate's 30 s age limit also bounds the age of the data, not just of the file.

Detectors (per coin; all thresholds are named in `O4WriterConfig`, exact Decimal, documented in `docs/pending/W61_A11_LIQ_ORACLE_SHADOW.md`)
  Inputs, all public HL `info` reads: `metaAndAssetCtxs` (markPx, oraclePx, openInterest in coins, dayNtlVlm; no source
  timestamp, so receipt time) and `l2Book` per watched coin (exchange `time` kept apart; receipt time used for freshness).
  HL's oracle price is the weighted median of the spot venues that feed it, so a move in it IS a move on "the venues that
  feed an oracle" (section 11 O4, detector i).
    THIN        min(bid, ask) HL book notional within `depth_band_pct` (2 %) of the mid < `thin_depth_max_usd` ($250k, the
                registered O4 thin-depth figure). HL returns 20 levels a side; when they stop inside the band the book is
                re-read with HL's own aggregation (`nSigFigs` 3, then 2) so the levels span it (`book_nsigfigs`). If even
                that stops inside the band the depth is a lower bound (`depth_truncated`): THIN can then only fire more
                often (defence side).
    PUMP        max over this coin's history readings in the last `window_ms` (60 min) of |oracle_now / oracle_then - 1|.
                Absolute (a dump attack counts too: blocking more, never less, than the registered up-only rule).
    DIVERGENCE  |markPx - oraclePx| / oraclePx.
    OI_SURGE    max over the window of openInterest_now / openInterest_then - 1 (coins, so price-free).
    VOL_SURGE   max over the window of dayNtlVlm_now / dayNtlVlm_then - 1. dayNtlVlm is a rolling 24 h sum, so a rise of
                `volume_surge_pct` (25 %) within an hour means last-hour volume >= 25 % of the earlier 24 h total, i.e. at
                least 6x the hourly mean (a lower bound: the hour that rolled off is subtracted).
  Veto reasons (any one vetoes the coin):
    THIN_BOOK_ORACLE_PUMP           THIN and PUMP >= `pump_alert_pct` (50 %, the registered detector-i pump figure)
    THIN_BOOK_ORACLE_DIVERGENCE     THIN and DIVERGENCE >= `divergence_alert_pct` (2 %)
    THIN_BOOK_SUDDEN_OI_OR_VOLUME   THIN and (OI_SURGE >= `oi_surge_pct` (50 %) or VOL_SURGE >= `volume_surge_pct`)
    ORACLE_DIVERGENCE_HARD          DIVERGENCE >= `divergence_hard_pct` (5 %), any book (screened on every listed perp)
    SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION  the registered detector ii (market cap <= $150M, top account >= 30 % of OI and
                                    >= $500k), evaluated only when the caller supplies measured `concentration` inputs; never
                                    filled with zeros (reported `not_evaluated` otherwise).
    DATA_MISSING_FAIL_CLOSED        a watched coin whose ctx or book is missing, stale (> `max_input_age_ms`) or invalid.
  The window detectors use only readings strictly before the current one (causal); the history is persisted between polls
  and a coin with no earlier reading reports `window_coverage_ms = 0` (so only THIN/DIVERGENCE can fire on a cold start).

Outputs
  * alert file (shadow or armed live): gate schema + per-coin metrics + `alert_sha256` seal.
  * `state/paper/o4_radar_history.json`: the rolling per-coin readings (atomic).
  * `state/paper/o4_manipulation_alert_status.json`: last poll status and errors (every poll).
  * `data/recorders/o4_manipulation_alerts.jsonl`: one sealed row per coin whose verdict CHANGED or is seen for the first time (append-only).

CLI
  python -m apex.liq_desk.o4_alert_writer --fixture                         # offline, deterministic, shadow path
  python -m apex.liq_desk.o4_alert_writer --allow-network --once --coins BTC ETH HYPE
  python -m apex.liq_desk.o4_alert_writer --allow-network --loop --interval-s 10 --coins ...      # shadow
  APEX_O4_ALERT_WRITER_ARM=WRITE_LIVE_O4_ALERT python -m apex.liq_desk.o4_alert_writer --allow-network --loop --arm-live \\
      --live-path <the path the runners' APEX_MANIPULATION_ALERT_PATH names>                       # owner only
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

from apex import live_recorders_suite as lrs
from apex.liq_desk.cascade_and_radar import O4RadarConfig

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
READ_ONLY_PUBLIC_DATA: bool = True
SCHEMA: str = "apex.liq_desk.o4_manipulation_alert.v1"
ROW_SCHEMA: str = "apex.liq_desk.o4_manipulation_alert_transition.v1"

DEFAULT_SHADOW_PATH = Path("state/paper/o4_manipulation_alert.json")
DEFAULT_HISTORY_PATH = Path("state/paper/o4_radar_history.json")
DEFAULT_STATUS_PATH = Path("state/paper/o4_manipulation_alert_status.json")
DEFAULT_LOG_PATH = Path("data/recorders/o4_manipulation_alerts.jsonl")
ARM_ENV = "APEX_O4_ALERT_WRITER_ARM"
ARM_PHRASE = "WRITE_LIVE_O4_ALERT"
GATE_PATH_ENV = "APEX_MANIPULATION_ALERT_PATH"
GATE_MAX_ALERT_AGE_MS = 30_000          # mirrors order_gate.O4_MAX_ALERT_AGE_MS (a test pins the two together)
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_WATCH = ("BTC", "ETH", "HYPE", "SOL", "ZEC", "XRP", "NEAR", "ENA", "DOGE", "SUI")
MAX_HISTORY_PER_COIN = 2_000
BOOK_NSIGFIGS_FALLBACK = (3, 2)          # HL aggregates the 20 levels coarser, so they reach the 2 % band (measured 2026-12-04:
                                         # the full-precision book stops well inside 2 % on every watched coin)

_REG = O4RadarConfig()                  # the registered O4 figures (docs/pending/liq_cascade_o2_o4.md section 3.1)
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_ONE = Decimal(1)

PostFn = Callable[[Mapping[str, Any]], Any]
ClockFn = Callable[[], int]

VETO_REASONS = (
    "THIN_BOOK_ORACLE_PUMP",
    "THIN_BOOK_ORACLE_DIVERGENCE",
    "THIN_BOOK_SUDDEN_OI_OR_VOLUME",
    "ORACLE_DIVERGENCE_HARD",
    "SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION",
    "DATA_MISSING_FAIL_CLOSED",
)


class O4WriterError(Exception):
    """Fail-closed writer error with a short machine-readable code (never upstream text)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


@dataclass(frozen=True)
class O4WriterConfig:
    depth_band_pct: Decimal = Decimal("0.02")
    thin_depth_max_usd: Decimal = _REG.thin_depth_max_usd
    pump_alert_pct: Decimal = _REG.pump_pct_alert
    divergence_alert_pct: Decimal = Decimal("0.02")
    divergence_hard_pct: Decimal = Decimal("0.05")
    oi_surge_pct: Decimal = Decimal("0.50")
    volume_surge_pct: Decimal = Decimal("0.25")
    window_ms: int = 3_600_000
    max_input_age_ms: int = 10_000
    low_cap_max_mcap_usd: Decimal = _REG.low_cap_max_mcap_usd
    single_account_oi_share_alert: Decimal = _REG.single_account_oi_share_alert
    single_account_min_notional_usd: Decimal = _REG.single_account_min_notional_usd
    concentration_max_age_ms: int = 3_600_000

    def as_doc(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


def _validate_cfg(cfg: O4WriterConfig | None) -> O4WriterConfig:
    c = cfg or O4WriterConfig()
    if not isinstance(c, O4WriterConfig):
        raise O4WriterError("BAD_CONFIG", "cfg type")
    for name, value in asdict(c).items():
        if isinstance(value, Decimal):
            if not value.is_finite() or value <= 0:
                raise O4WriterError("BAD_CONFIG", name)
        elif type(value) is not int or value <= 0:
            raise O4WriterError("BAD_CONFIG", name)
    if c.depth_band_pct >= _ONE or c.max_input_age_ms >= GATE_MAX_ALERT_AGE_MS:
        raise O4WriterError("BAD_CONFIG", "band/age")
    return c


# --------------------------------------------------------------------------- strict parsing (pure)
def _dec(value: Any, field_name: str, *, positive: bool = False, nonneg: bool = False) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise O4WriterError("BAD_NUMBER", field_name)
    try:
        d = Decimal(str(value).strip()) if isinstance(value, (str, int, Decimal)) else None
    except (InvalidOperation, ValueError):
        d = None
    if d is None or not d.is_finite() or (positive and d <= 0) or (nonneg and d < 0):
        raise O4WriterError("BAD_NUMBER", field_name)
    return d


def _token(name: Any) -> str:
    if not isinstance(name, str) or not name or name != name.strip() or len(name) > 32:
        raise O4WriterError("BAD_COIN", "coin name")
    return name.upper()


def parse_meta_and_asset_ctxs(doc: Any, receipt_ms: int) -> dict[str, dict[str, Any]]:
    """HL `metaAndAssetCtxs` -> {COIN: {mark, oracle, oi_coins, day_ntl_usd, receipt_ms}}. A coin whose fields are missing
    or not finite is left out (a watched coin missing here is vetoed downstream: fail closed)."""
    if not (isinstance(doc, list) and len(doc) == 2 and isinstance(doc[0], Mapping) and isinstance(doc[1], list)):
        raise O4WriterError("BAD_CTX", "shape")
    universe = doc[0].get("universe")
    if not isinstance(universe, list) or len(universe) != len(doc[1]):
        raise O4WriterError("BAD_CTX", "universe")
    out: dict[str, dict[str, Any]] = {}
    for meta, ctx in zip(universe, doc[1]):
        if not isinstance(meta, Mapping) or not isinstance(ctx, Mapping) or meta.get("isDelisted") is True:
            continue
        try:
            coin = _token(meta.get("name"))
            row = {
                "mark": _dec(ctx.get("markPx"), "markPx", positive=True),
                "oracle": _dec(ctx.get("oraclePx"), "oraclePx", positive=True),
                "oi_coins": _dec(ctx.get("openInterest"), "openInterest", nonneg=True),
                "day_ntl_usd": _dec(ctx.get("dayNtlVlm"), "dayNtlVlm", nonneg=True),
                "receipt_ms": int(receipt_ms),
            }
        except O4WriterError:
            continue
        out[coin] = row
    return out


def parse_l2_book(doc: Any, receipt_ms: int, band_pct: Decimal) -> dict[str, Any]:
    """HL `l2Book` -> notional within `band_pct` of the mid on each side. Exchange `time` is kept, never compared to PC."""
    if not isinstance(doc, Mapping) or not isinstance(doc.get("levels"), list) or len(doc["levels"]) != 2:
        raise O4WriterError("BAD_BOOK", "shape")
    bids, asks = doc["levels"]
    if not isinstance(bids, list) or not isinstance(asks, list) or not bids or not asks:
        raise O4WriterError("BAD_BOOK", "empty side")

    def side(levels: list) -> list[tuple[Decimal, Decimal]]:
        out = []
        for lv in levels:
            if not isinstance(lv, Mapping):
                raise O4WriterError("BAD_BOOK", "level")
            out.append((_dec(lv.get("px"), "px", positive=True), _dec(lv.get("sz"), "sz", positive=True)))
        return out

    b, a = side(bids), side(asks)
    if any(b[i][0] < b[i + 1][0] for i in range(len(b) - 1)) or any(a[i][0] > a[i + 1][0] for i in range(len(a) - 1)):
        raise O4WriterError("BAD_BOOK", "unsorted")
    if b[0][0] >= a[0][0]:
        raise O4WriterError("BAD_BOOK", "crossed")
    exch = doc.get("time")
    exch_ms = exch if type(exch) is int and exch > 0 else None
    with localcontext(_CTX):
        mid = (b[0][0] + a[0][0]) / 2
        lo, hi = mid * (_ONE - band_pct), mid * (_ONE + band_pct)
        bid_usd = sum((px * sz for px, sz in b if px >= lo), _ZERO)
        ask_usd = sum((px * sz for px, sz in a if px <= hi), _ZERO)
        truncated = b[-1][0] >= lo or a[-1][0] <= hi
    return {"mid": mid, "bid_depth_usd": bid_usd, "ask_depth_usd": ask_usd, "depth_truncated": truncated,
            "levels": [len(b), len(a)], "book_exch_ms": exch_ms, "receipt_ms": int(receipt_ms)}


def read_book_covering_band(post: PostFn, coin: str, clock: ClockFn, band_pct: Decimal) -> dict[str, Any]:
    """Full-precision book first; while its 20 levels stop inside the band, re-read with coarser HL aggregation
    (`nSigFigs` 3 then 2). Aggregated levels are price buckets, so the band edge is exact only to one bucket
    (`book_nsigfigs` says which read was used; `depth_truncated` stays True if even nSigFigs=2 stops inside the band)."""
    book = parse_l2_book(post({"type": "l2Book", "coin": coin}), int(clock()), band_pct)
    book["book_nsigfigs"] = None
    for sig in BOOK_NSIGFIGS_FALLBACK:
        if not book["depth_truncated"]:
            break
        book = parse_l2_book(post({"type": "l2Book", "coin": coin, "nSigFigs": sig}), int(clock()), band_pct)
        book["book_nsigfigs"] = sig
    return book


# --------------------------------------------------------------------------- history (pure)
def _hist_rows(history: Mapping[str, Any], coin: str, before_ms: int, window_ms: int) -> list[tuple[int, Decimal, Decimal, Decimal]]:
    """Earlier readings of `coin` strictly before `before_ms` and inside the window: (receipt_ms, oracle, oi, day_ntl)."""
    rows = []
    for item in (history.get(coin) or []):
        try:
            ts, oracle, oi, vol = item
            ts = int(ts)
            if before_ms - window_ms <= ts < before_ms:
                rows.append((ts, _dec(oracle, "h.oracle", positive=True), _dec(oi, "h.oi", nonneg=True),
                             _dec(vol, "h.vol", nonneg=True)))
        except (TypeError, ValueError, O4WriterError):
            continue
    return rows


def update_history(history: Mapping[str, Any], ctx: Mapping[str, Mapping[str, Any]], now_ms: int,
                   window_ms: int) -> dict[str, list]:
    """Append the current readings and drop anything older than the window (strings for exact decimals)."""
    out: dict[str, list] = {}
    for coin, items in (history or {}).items():
        if isinstance(coin, str) and isinstance(items, list):
            kept = [it for it in items if isinstance(it, list) and len(it) == 4 and isinstance(it[0], int)
                    and now_ms - window_ms <= it[0] <= now_ms]
            if kept:
                out[coin] = kept
    for coin, row in ctx.items():
        lst = out.setdefault(coin, [])
        if not lst or lst[-1][0] < row["receipt_ms"]:
            lst.append([int(row["receipt_ms"]), str(row["oracle"]), str(row["oi_coins"]), str(row["day_ntl_usd"])])
        out[coin] = lst[-MAX_HISTORY_PER_COIN:]
    return out


# --------------------------------------------------------------------------- the detectors (pure)
def evaluate_o4_alerts(
    ctx: Mapping[str, Mapping[str, Any]],
    books: Mapping[str, Mapping[str, Any]],
    history: Mapping[str, Any],
    now_ms: int,
    *,
    watch: Sequence[str],
    concentration: Mapping[str, Mapping[str, Any]] | None = None,
    cfg: O4WriterConfig | None = None,
) -> dict[str, Any]:
    """Per-coin verdicts. `now_ms` is the PC receipt clock at evaluation; inputs older than `max_input_age_ms` are stale.
    Watched coins get every detector; every other listed perp is screened for ORACLE_DIVERGENCE_HARD only."""
    c = _validate_cfg(cfg)
    if type(now_ms) is not int or now_ms <= 0:
        raise O4WriterError("BAD_CLOCK", "now_ms")
    watch_set = {_token(w) for w in watch}
    concentration = concentration or {}
    coins: dict[str, dict[str, Any]] = {}
    oldest: int | None = None

    def fresh(receipt: Any) -> bool:
        return type(receipt) is int and 0 <= now_ms - receipt <= c.max_input_age_ms

    with localcontext(_CTX):
        for coin in sorted(set(ctx) | watch_set):
            row, book = ctx.get(coin), books.get(coin)
            reasons: list[str] = []
            metrics: dict[str, Any] = {}
            evaluated: list[str] = []
            watched = coin in watch_set
            ctx_ok = row is not None and fresh(row.get("receipt_ms"))
            if not ctx_ok:
                if watched:
                    coins[coin] = {"veto": True, "reasons": ["DATA_MISSING_FAIL_CLOSED"], "watched": True,
                                   "metrics": {"missing": "ctx"}, "evaluated": []}
                continue
            oldest = row["receipt_ms"] if oldest is None else min(oldest, row["receipt_ms"])
            div = abs(row["mark"] - row["oracle"]) / row["oracle"]
            metrics["oracle_divergence_pct"] = div
            evaluated.append("ORACLE_DIVERGENCE_HARD")
            if div >= c.divergence_hard_pct:
                reasons.append("ORACLE_DIVERGENCE_HARD")
            if watched:
                if book is None or not fresh(book.get("receipt_ms")):
                    reasons.append("DATA_MISSING_FAIL_CLOSED")
                    metrics["missing"] = "book"
                else:
                    oldest = min(oldest, book["receipt_ms"])
                    thin_depth = min(book["bid_depth_usd"], book["ask_depth_usd"])
                    thin = thin_depth < c.thin_depth_max_usd
                    past = _hist_rows(history, coin, row["receipt_ms"], c.window_ms)
                    pump = max((abs(row["oracle"] / o - _ONE) for _, o, _, _ in past), default=_ZERO)
                    oi_surge = max((row["oi_coins"] / oi - _ONE for _, _, oi, _ in past if oi > 0), default=_ZERO)
                    vol_surge = max((row["day_ntl_usd"] / v - _ONE for _, _, _, v in past if v > 0), default=_ZERO)
                    coverage = row["receipt_ms"] - min((t for t, _, _, _ in past), default=row["receipt_ms"])
                    metrics.update({
                        "min_side_depth_usd": thin_depth, "bid_depth_usd": book["bid_depth_usd"],
                        "ask_depth_usd": book["ask_depth_usd"], "depth_truncated": bool(book["depth_truncated"]),
                        "book_nsigfigs": book.get("book_nsigfigs"),
                        "thin_book": thin, "oracle_move_window_pct": pump, "oi_surge_window_pct": oi_surge,
                        "volume_surge_window_pct": vol_surge, "window_coverage_ms": coverage,
                        "history_points": len(past), "oi_usd": row["oi_coins"] * row["mark"],
                    })
                    evaluated += ["THIN_BOOK_ORACLE_PUMP", "THIN_BOOK_ORACLE_DIVERGENCE", "THIN_BOOK_SUDDEN_OI_OR_VOLUME"]
                    if thin and pump >= c.pump_alert_pct:
                        reasons.append("THIN_BOOK_ORACLE_PUMP")
                    if thin and div >= c.divergence_alert_pct:
                        reasons.append("THIN_BOOK_ORACLE_DIVERGENCE")
                    if thin and (oi_surge >= c.oi_surge_pct or vol_surge >= c.volume_surge_pct):
                        reasons.append("THIN_BOOK_SUDDEN_OI_OR_VOLUME")
                conc = concentration.get(coin)
                if conc is not None:
                    try:
                        if not isinstance(conc, Mapping):
                            raise O4WriterError("BAD_CONCENTRATION", coin)
                        ts = conc.get("ts_ms")
                        if type(ts) is not int or not 0 <= now_ms - ts <= c.concentration_max_age_ms:
                            raise O4WriterError("STALE_CONCENTRATION", coin)
                        top = _dec(conc.get("top_account_oi_usd"), "top_account_oi_usd", nonneg=True)
                        mcap = _dec(conc.get("perp_market_cap_usd"), "perp_market_cap_usd", positive=True)
                        oi_usd = row["oi_coins"] * row["mark"]
                        share = top / oi_usd if oi_usd > 0 else _ZERO
                        metrics.update({"top_account_oi_share": share, "perp_market_cap_usd": mcap})
                        evaluated.append("SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION")
                        if (oi_usd > 0 and mcap <= c.low_cap_max_mcap_usd and share >= c.single_account_oi_share_alert
                                and top >= c.single_account_min_notional_usd):
                            reasons.append("SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION")
                    except O4WriterError as exc:
                        metrics["concentration_error"] = exc.code
            if watched or reasons:
                coins[coin] = {"veto": bool(reasons), "reasons": reasons, "watched": watched, "metrics": metrics,
                               "evaluated": evaluated,
                               "not_evaluated": ([] if "SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION" in evaluated
                                                 or not watched else ["SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION"])}
    vetoed = sorted(k for k, v in coins.items() if v["veto"])
    return {"evaluated_at_ms": now_ms, "inputs_oldest_receipt_ms": oldest, "watch": sorted(watch_set),
            "coins": coins, "o4_vetoed_tokens": vetoed, "config": c.as_doc()}


def build_alert_doc(report: Mapping[str, Any], *, mode: str) -> dict[str, Any]:
    """The file the gate reads: `now_ms` + `o4_vetoed_tokens` first-class, everything else finite/str/bool, sealed."""
    if mode not in ("SHADOW", "ARMED_LIVE"):
        raise O4WriterError("BAD_MODE", mode)
    stamp = report.get("inputs_oldest_receipt_ms")
    if type(stamp) is not int or stamp <= 0:
        raise O4WriterError("NO_VALID_INPUT", "no fresh input decided this snapshot")
    tokens = list(report["o4_vetoed_tokens"])
    if any(not isinstance(t, str) or not t or t != t.strip() for t in tokens):
        raise O4WriterError("BAD_TOKEN", "token list")
    doc = lrs._canonicalize({
        "schema": SCHEMA,
        "now_ms": stamp,
        "o4_vetoed_tokens": tokens,
        "writer_mode": mode,
        "blocks": "OPENING_ORDERS_ONLY_REDUCTIONS_NEVER_BLOCKED",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "evaluated_at_ms": report["evaluated_at_ms"],
        "watch": report["watch"],
        "coins": report["coins"],
        "config": report["config"],
    })
    doc["alert_sha256"] = lrs.sha256_canonical(doc)
    return doc


def verify_alert_doc(doc: Any) -> bool:
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA or doc.get("live_order_capable") is not False:
        return False
    body = {k: v for k, v in doc.items() if k != "alert_sha256"}
    try:
        return doc.get("alert_sha256") == lrs.sha256_canonical(body)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- arming (the owner's act)
def resolve_live_target(arm_live: bool, live_path: str | Path | None, env: Mapping[str, str] | None = None) -> Path | None:
    """None unless the owner armed it: `arm_live` AND env APEX_O4_ALERT_WRITER_ARM == WRITE_LIVE_O4_ALERT AND a path."""
    if not arm_live:
        return None
    env = os.environ if env is None else env
    if env.get(ARM_ENV) != ARM_PHRASE:
        raise O4WriterError("NOT_ARMED", f"{ARM_ENV} must equal the arming phrase")
    target = live_path or env.get(GATE_PATH_ENV)
    if not target:
        raise O4WriterError("NO_LIVE_PATH", "pass --live-path or set the gate's path variable")
    p = Path(target)
    if p.resolve() == DEFAULT_SHADOW_PATH.resolve():
        raise O4WriterError("LIVE_EQUALS_SHADOW", "the live target must be the runners' path, not the shadow file")
    return p


# --------------------------------------------------------------------------- transports
def check_request(body: Any) -> None:
    """Only the two public info reads this writer needs."""
    if not isinstance(body, Mapping):
        raise O4WriterError("REFUSED_REQUEST", "body")
    if dict(body) == {"type": "metaAndAssetCtxs"}:
        return
    if body.get("type") == "l2Book" and (set(body) == {"type", "coin"} or (
            set(body) == {"type", "coin", "nSigFigs"} and body.get("nSigFigs") in BOOK_NSIGFIGS_FALLBACK)):
        _token(body.get("coin"))
        return
    raise O4WriterError("REFUSED_REQUEST", "info type")


def refusing_post(body: Mapping[str, Any]) -> Any:
    raise O4WriterError("NETWORK_DISABLED", "allow_network is False")


def hl_info_post(body: Mapping[str, Any]) -> Any:
    """One public HL info read through the shared rate budget (apex.ratelimit, research priority, no retry loop)."""
    check_request(body)
    from apex.data.funding import _get                  # lazy: shared budget, 429 back-off
    raw = _get(HL_INFO_URL, json.dumps(dict(body)).encode(), timeout=8, priority="research", retry=False)
    return json.loads(raw, parse_float=Decimal)


def wall_clock_ms() -> int:
    return time.time_ns() // 1_000_000


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- one poll (I/O shell)
def run_o4_poll(
    *,
    watch: Sequence[str] = DEFAULT_WATCH,
    allow_network: bool = False,
    post: PostFn | None = None,
    clock: ClockFn = wall_clock_ms,
    concentration: Mapping[str, Mapping[str, Any]] | None = None,
    cfg: O4WriterConfig | None = None,
    shadow_path: Path | None = DEFAULT_SHADOW_PATH,
    history_path: Path | None = DEFAULT_HISTORY_PATH,
    status_path: Path | None = DEFAULT_STATUS_PATH,
    log_path: Path | None = DEFAULT_LOG_PATH,
    live_target: Path | None = None,
    fixture: bool = False,
) -> dict[str, Any]:
    """Read ctx + books, evaluate, write the shadow alert (and the live one only when armed and the poll is complete)."""
    c = _validate_cfg(cfg)
    if live_target is not None and fixture:
        raise O4WriterError("ARM_WITH_FIXTURE_REFUSED", "never arm the live path with fixture data")
    tx = post if post is not None else (hl_info_post if allow_network else refusing_post)
    errors: list[dict[str, str]] = []
    ctx: dict[str, dict[str, Any]] = {}
    books: dict[str, dict[str, Any]] = {}
    try:
        doc = tx({"type": "metaAndAssetCtxs"})
        ctx = parse_meta_and_asset_ctxs(doc, int(clock()))
    except O4WriterError as exc:
        errors.append({"source": "metaAndAssetCtxs", "code": exc.code})
    except Exception as exc:  # noqa: BLE001 - one transport failure is a status, never a crash
        errors.append({"source": "metaAndAssetCtxs", "code": type(exc).__name__})
    watch_tokens = [_token(w) for w in watch]
    if ctx:
        for coin in watch_tokens:
            try:
                books[coin] = read_book_covering_band(tx, coin, clock, c.depth_band_pct)
            except O4WriterError as exc:
                errors.append({"source": f"l2Book:{coin}", "code": exc.code})
            except Exception as exc:  # noqa: BLE001
                errors.append({"source": f"l2Book:{coin}", "code": type(exc).__name__})
    history = (_read_json(history_path) if history_path is not None and history_path.exists() else None) or {}
    if not isinstance(history, Mapping):
        errors.append({"source": "history", "code": "CORRUPT_HISTORY_RESET"})
        history = {}
    now_ms = int(clock())
    status = "NO_VALID_INPUT"
    alert = live_doc = None
    action = {"shadow": "not_written", "live": "not_armed" if live_target is None else "not_written"}
    if ctx:
        report = evaluate_o4_alerts(ctx, books, history, now_ms, watch=watch_tokens, concentration=concentration, cfg=c)
        complete = not errors and all(coin in books and coin in ctx for coin in watch_tokens)
        status = "OK" if complete else "DEGRADED"
        alert = build_alert_doc(report, mode="SHADOW")
        if shadow_path is not None:
            lrs.write_json_atomic(shadow_path, alert)
            action["shadow"] = "written"
        if live_target is not None:
            if complete:
                live_doc = build_alert_doc(report, mode="ARMED_LIVE")
                lrs.write_json_atomic(live_target, live_doc)
                action["live"] = "written"
            else:
                action["live"] = "withheld_incomplete_poll_gate_fails_closed"
        prev = _read_json(shadow_path.with_suffix(".prev.json")) if shadow_path is not None else None
        if log_path is not None:
            prev_coins = (prev or {}).get("coins", {}) if isinstance(prev, Mapping) else {}
            for coin, verdict in report["coins"].items():
                before = prev_coins.get(coin) if isinstance(prev_coins, Mapping) else None
                if not isinstance(before, Mapping):                      # first sighting of the coin is a transition too
                    before = {"veto": None}
                if before.get("veto") is not verdict["veto"] or (verdict["veto"] and
                                                                   list(before.get("reasons", [])) != verdict["reasons"]):
                    row = lrs._canonicalize({"schema": ROW_SCHEMA, "coin": coin, "veto": verdict["veto"],
                                             "reasons": verdict["reasons"], "metrics": verdict["metrics"],
                                             "alert_now_ms": alert["now_ms"], "evaluated_at_ms": now_ms})
                    row["row_sha256"] = lrs.sha256_canonical(row)
                    lrs.append_jsonl_record(log_path, row)
        if shadow_path is not None:
            lrs.write_json_atomic(shadow_path.with_suffix(".prev.json"), {"coins": {k: {"veto": v["veto"], "reasons": v["reasons"]}
                                                                                    for k, v in report["coins"].items()}})
        if history_path is not None:
            lrs.write_json_atomic(history_path, update_history(history, ctx, now_ms, c.window_ms))
    if status_path is not None:
        lrs.write_json_atomic(status_path, {"schema": SCHEMA + ".status", "status": status, "evaluated_at_ms": now_ms,
                                            "errors": errors[:200], "action": action, "fixture": fixture,
                                            "network_enabled": tx is not refusing_post,
                                            "o4_vetoed_tokens": alert["o4_vetoed_tokens"] if alert else None})
    return {"status": status, "errors": errors, "alert": alert, "live_alert": live_doc, "action": action}


# --------------------------------------------------------------------------- deterministic fixture
FIXTURE_NOW_MS = 1_796_380_800_000  # 2026-12-04T12:00:00Z


def fixture_post(now_ms: int = FIXTURE_NOW_MS, *, jelly_pump: bool = True) -> PostFn:
    """BTC deep and calm; JELLY thin with its mark 8 % over the oracle (a JELLY-style squeeze) when `jelly_pump`."""
    def book(mid: Decimal, step: Decimal, size: Decimal) -> dict[str, Any]:
        bids = [{"px": str(mid - step * (i + 1)), "sz": str(size), "n": 1} for i in range(20)]
        asks = [{"px": str(mid + step * (i + 1)), "sz": str(size), "n": 1} for i in range(20)]
        return {"coin": "", "time": now_ms - 50, "levels": [bids, asks]}

    def post(body: Mapping[str, Any]) -> Any:
        check_request(body)
        if body["type"] == "metaAndAssetCtxs":
            jelly_mark = "0.0540" if jelly_pump else "0.0500"
            return [{"universe": [{"name": "BTC"}, {"name": "JELLY"}]},
                    [{"markPx": "60000", "oraclePx": "60010", "openInterest": "30000", "dayNtlVlm": "4000000000"},
                     {"markPx": jelly_mark, "oraclePx": "0.0500", "openInterest": "90000000", "dayNtlVlm": "2000000"}]]
        if body["coin"] == "BTC":
            return book(Decimal("60000"), Decimal("1"), Decimal("50"))
        return book(Decimal("0.0500"), Decimal("0.0001"), Decimal("20000"))
    return post


def _fixture_clock(now_ms: int = FIXTURE_NOW_MS) -> ClockFn:
    ticks = iter(range(now_ms, now_ms + 10_000, 10))
    return lambda: next(ticks)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="O4 manipulation radar alert writer (shadow by default)")
    ap.add_argument("--allow-network", action="store_true")
    ap.add_argument("--fixture", action="store_true")
    ap.add_argument("--coins", nargs="*", default=None, help="the runners' coin universe (default: the liq-map study coins)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval-s", type=float, default=10.0)
    ap.add_argument("--max-polls", type=int, default=0, help="0 = forever with --loop")
    ap.add_argument("--arm-live", action="store_true", help="owner only; also needs the arming env phrase")
    ap.add_argument("--live-path", default=None)
    ap.add_argument("--shadow-path", default=str(DEFAULT_SHADOW_PATH))
    ap.add_argument("--state-dir", default=None, help="put history/status/log under this folder (tests, smoke runs)")
    a = ap.parse_args(argv)
    if not 1.0 <= a.interval_s <= 15.0:
        ap.error("--interval-s must be within 1..15 s so the gate's 30 s limit is met")
    live = resolve_live_target(a.arm_live, a.live_path)
    coins = a.coins or (["BTC", "JELLY"] if a.fixture else list(DEFAULT_WATCH))
    post = fixture_post() if a.fixture else None
    clock = _fixture_clock() if a.fixture else wall_clock_ms
    n = 0
    while True:
        extra: dict[str, Any] = {}
        if a.state_dir:
            sd = Path(a.state_dir)
            extra = {"history_path": sd / "o4_radar_history.json", "status_path": sd / "o4_manipulation_alert_status.json",
                     "log_path": sd / "o4_manipulation_alerts.jsonl"}
        res = run_o4_poll(watch=coins, allow_network=a.allow_network, post=post, clock=clock,
                          shadow_path=Path(a.shadow_path), live_target=live, fixture=a.fixture, **extra)
        print(json.dumps({"status": res["status"], "action": res["action"], "errors": res["errors"][:5],
                          "o4_vetoed_tokens": (res["alert"] or {}).get("o4_vetoed_tokens")}), flush=True)
        n += 1
        if not a.loop or (a.max_polls and n >= a.max_polls) or a.fixture:
            return 0 if res["status"] != "NO_VALID_INPUT" else 2
        time.sleep(a.interval_s)


if __name__ == "__main__":
    raise SystemExit(main())
