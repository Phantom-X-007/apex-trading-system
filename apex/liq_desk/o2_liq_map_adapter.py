"""O2 adapter: real `scripts/hl_liq_map.py` snapshots into the O2 liquidation-map engine (Track C, Pure Lane A).

Why: the O2 engine (`cascade_and_radar.build_hl_liquidation_map`, `evaluate_front_run_magnet`, `evaluate_ride_chain`) has
only ever seen fixtures, while `scripts/hl_liq_map.py` has been writing real public HL liquidation maps to
`state/liq_map/<UTC>.json.gz` since 2026-11-26. Nothing converted one into the other. This module does, read-only, paper
only, and records what the engine would have said at each snapshot so the two pending registrations can be scored on the
same evidence (merged registration proposal: `docs/pending/liq_cascade_o2_merged_registration.md`).

What a snapshot holds (read from hl_liq_map.py; not changed): `t_ms` (PC clock, when the reads finished), and per coin the
`mark` read after the positions, plus long/short liquidation NOTIONAL summed in `bin_pct` (0.25 %) bins of the mark out to
+-`span_pct` (15 %). Addresses, per-position leverage and entry prices are NOT stored (by design).

Conversion (exact Decimal; every loss is flagged in the output, nothing is invented)
  * One aggregated `PublicLeveragedPosition` per (coin, side, bin): `notional_usd` = the bin's notional, `liq_px` =
    mark x (1 + (b + 0.5) x bin_pct / 100) (the bin centre, so the liquidation price is known to +-bin_pct/2 = +-0.125 %).
    A 0.25 % bin centre always falls inside one 50 bp engine bucket, so the engine's bucketing loses nothing more.
  * `wallet` / `position_id` = "bin:<COIN>:<SIDE>:<b>": the engine's `unique_wallets` counts BINS here, not wallets
    (`unique_wallets_meaning = "bins"`). `leverage` = 1 and `entry_px` = mark are placeholders the engine requires but the
    map and both O2 decisions never read (`leverage_known = False`); `avg_leverage` in the output is therefore meaningless.
  * `inverted` notional (a long already past its liquidation price, or a short) is reported as-is, not mapped.

Market context (the engine's `MarketMomentumSnapshot`), causal: only data at or before the snapshot `t_ms`
  Source TAPE (default; `data/hl/tape`, the recorder that already runs; GROUND_TRUTH section 2 tape row):
    mark_px          the snapshot's own mark (same number the bins are measured from).
    prev_mark_px     mark_px x ctx_mark(t - 15 min) / ctx_mark(t): the momentum is measured on ONE series (the tape's ctx mark,
                     receipt clock), so mixing the snapshot mark with a tape mark adds no basis. `MOMENTUM_LOOKBACK_MS` is an
                     adapter choice the registrations leave open; the merged registration pins it.
    oi_usd           tape ctx `oi` (coins) at the latest row <= t, within `CTX_MAX_AGE_MS` (120 s: ctx is written every 60 s)
                     x mark_px.
    volume_1h_usd    sum of px x sz of every tape trade in [t - 1 h, t) (exchange clock; cross-clock with the PC `t_ms`,
                     bounded by the hourly time sync; flagged `cross_clock`).
    depth_1pct       the latest tape book snapshot <= t within `BOOK_MAX_AGE_MS` (30 s; exchange clock, flagged): notional
                     within 1 % of its mid per side. The recorder keeps 20 levels; if the 20th is still inside 1 % the depth is
                     a lower bound (`depth_truncated`), which inflates the engine's depth ratio: reported, never hidden.
  Source HL (live, injectable `post`, network off by default) for a snapshot taken moments ago: metaAndAssetCtxs (mark, OI),
    l2Book (1 % depth) and 1-minute candleSnapshot (momentum ratio from closes 15 min apart; volume = sum v x close over the
    last 60 CLOSED bars, an approximation flagged `volume_kind`). Refused unless every receipt is within 30 s of `t_ms`.
  Missing or stale context fails closed per coin (`status = NO_MARKET_CONTEXT:<why>`); zeros are never filled in.

O4 coupling: an optional O4 alert doc (`o4_alert_writer`) vetoes a coin's O2 signals when its `now_ms` is within 30 s
before `t_ms` (same PC clock). Historical snapshots have none (`o4_alert = "NOT_AVAILABLE"`).

Outputs (paper evidence only; never read by any order path)
  * `data/recorders/o2_liq_map_engine.jsonl`: one sealed row per (snapshot, coin); a snapshot already in the log is skipped.
  * `state/paper/o2_liq_map_engine.json`: sealed doc for the newest snapshot processed.

CLI
  python -m apex.liq_desk.o2_liq_map_adapter --snaps state/liq_map --tape data/hl/tape
  python -m apex.liq_desk.o2_liq_map_adapter --fixture
"""
from __future__ import annotations

import argparse
import gzip
import json
from collections.abc import Callable, Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

from apex import live_recorders_suite as lrs
from apex.liq_desk import cascade_and_radar as cr

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.liq_desk.o2_liq_map_adapter.v1"
ROW_SCHEMA: str = "apex.liq_desk.o2_liq_map_engine_row.v1"

DEFAULT_SNAPS = Path("state/liq_map")
DEFAULT_TAPE = Path("data/hl/tape")
DEFAULT_ROWS_PATH = Path("data/recorders/o2_liq_map_engine.jsonl")
DEFAULT_LATEST_PATH = Path("state/paper/o2_liq_map_engine.json")
MOMENTUM_LOOKBACK_MS = 900_000
CTX_MAX_AGE_MS = 120_000
BOOK_MAX_AGE_MS = 30_000
VOLUME_WINDOW_MS = 3_600_000
DEPTH_BAND = Decimal("0.01")
LIVE_MAX_SKEW_MS = 30_000
O4_ALERT_MAX_AGE_MS = 30_000
HL_INFO_URL = "https://api.hyperliquid.xyz/info"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)

PostFn = Callable[[Mapping[str, Any]], Any]
ClockFn = Callable[[], int]


class O2AdapterError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _d(value: Any, name: str, *, positive: bool = False, nonneg: bool = False) -> Decimal:
    """Exact Decimal from str/int/Decimal, or from a float through its shortest repr (the snapshot is float JSON)."""
    if isinstance(value, bool) or value is None:
        raise O2AdapterError("BAD_NUMBER", name)
    try:
        d = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise O2AdapterError("BAD_NUMBER", name) from None
    if not d.is_finite() or (positive and d <= 0) or (nonneg and d < 0):
        raise O2AdapterError("BAD_NUMBER", name)
    return d


# --------------------------------------------------------------------------- snapshot -> positions (pure)
def load_snapshot(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    validate_snapshot(doc)
    return doc


def validate_snapshot(doc: Any) -> None:
    if not isinstance(doc, Mapping) or type(doc.get("t_ms")) is not int or doc["t_ms"] <= 0:
        raise O2AdapterError("BAD_SNAPSHOT", "t_ms")
    if not isinstance(doc.get("map"), Mapping):
        raise O2AdapterError("BAD_SNAPSHOT", "map")
    _d(doc.get("bin_pct"), "bin_pct", positive=True)


def snapshot_positions(doc: Mapping[str, Any], coin: str) -> tuple[Decimal, list[dict[str, Any]], dict[str, Any]]:
    """(mark, aggregated per-bin positions for the engine, conversion notes) for one coin of one snapshot."""
    validate_snapshot(doc)
    row = doc["map"].get(coin)
    if not isinstance(row, Mapping):
        raise O2AdapterError("COIN_NOT_IN_SNAPSHOT", coin)
    mark = _d(row.get("mark"), "mark", positive=True)
    bin_pct = _d(doc["bin_pct"], "bin_pct", positive=True)
    t_ms = doc["t_ms"]
    out: list[dict[str, Any]] = []
    with localcontext(_CTX):
        for side in ("long", "short"):
            bins = row.get(side) or {}
            if not isinstance(bins, Mapping):
                raise O2AdapterError("BAD_SNAPSHOT", f"{coin}.{side}")
            for key in sorted(bins, key=lambda k: int(k)):
                b = int(key)
                if (side == "long" and b >= 0) or (side == "short" and b < 0):
                    raise O2AdapterError("BAD_SNAPSHOT", f"{coin}.{side} bin {b} on the wrong side of the mark")
                ntl = _d(bins[key], f"{coin}.{side}.{b}", nonneg=True)
                if ntl == 0:
                    continue
                liq = mark * (_ONE + (Decimal(b) + Decimal("0.5")) * bin_pct / _HUNDRED)
                tag = f"bin:{coin.upper()}:{side.upper()}:{b}"
                out.append({"position_id": tag, "wallet": tag, "coin": coin.upper(), "side": side.upper(),
                            "notional_usd": ntl, "entry_px": mark, "liq_px": liq, "leverage": _ONE, "ts_ms": t_ms})
    notes = {
        "bins": len(out), "bin_pct": bin_pct, "liq_px_resolution_pct": bin_pct / 2,
        "unique_wallets_meaning": "bins", "leverage_known": False, "entry_px_known": False,
        "inverted_notional_usd": _d(row.get("inverted", 0), "inverted", nonneg=True),
        "long_covered_usd": _d(row.get("long_ntl", 0), "long_ntl", nonneg=True),
        "short_covered_usd": _d(row.get("short_ntl", 0), "short_ntl", nonneg=True),
        "addresses_read": doc.get("addresses"), "accounts_read_ok": doc.get("read_ok"),
    }
    return mark, out, notes


# --------------------------------------------------------------------------- market context (pure)
def _depth(levels_b: Sequence[tuple[Decimal, Decimal]], levels_a: Sequence[tuple[Decimal, Decimal]]) -> tuple[Decimal, Decimal, bool]:
    if not levels_b or not levels_a:
        raise O2AdapterError("BAD_BOOK", "empty side")
    b = sorted(levels_b, key=lambda x: -x[0])
    a = sorted(levels_a, key=lambda x: x[0])
    if b[0][0] >= a[0][0]:
        raise O2AdapterError("BAD_BOOK", "crossed")
    with localcontext(_CTX):
        mid = (b[0][0] + a[0][0]) / 2
        lo, hi = mid * (_ONE - DEPTH_BAND), mid * (_ONE + DEPTH_BAND)
        bid = sum((p * s for p, s in b if p >= lo), _ZERO)
        ask = sum((p * s for p, s in a if p <= hi), _ZERO)
        return bid, ask, (b[-1][0] >= lo or a[-1][0] <= hi)


def market_context_from_tape_rows(coin: str, t_ms: int, mark_px: Decimal, ctx_rows: Sequence[Mapping[str, Any]],
                                  book_rows: Sequence[Mapping[str, Any]], trade_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """MarketMomentumSnapshot fields for `coin` at `t_ms` from tape rows. Rows after `t_ms` are ignored (causal)."""
    coin = coin.upper()
    ctx = sorted((r for r in ctx_rows if str(r.get("coin")).upper() == coin and int(r["time"]) <= t_ms), key=lambda r: int(r["time"]))
    if not ctx or t_ms - int(ctx[-1]["time"]) > CTX_MAX_AGE_MS:
        raise O2AdapterError("NO_MARKET_CONTEXT", "ctx_missing_or_stale")
    now_row = ctx[-1]
    lb = t_ms - MOMENTUM_LOOKBACK_MS
    prev = [r for r in ctx if int(r["time"]) <= lb]
    if not prev or lb - int(prev[-1]["time"]) > CTX_MAX_AGE_MS:
        raise O2AdapterError("NO_MARKET_CONTEXT", "momentum_reference_missing")
    books = [r for r in book_rows if str(r.get("coin")).upper() == coin and int(r["time"]) <= t_ms]
    if not books:
        raise O2AdapterError("NO_MARKET_CONTEXT", "book_missing")
    bt = max(int(r["time"]) for r in books)
    if t_ms - bt > BOOK_MAX_AGE_MS:
        raise O2AdapterError("NO_MARKET_CONTEXT", "book_stale")
    snap = [r for r in books if int(r["time"]) == bt]
    bids = [(_d(r["px"], "px", positive=True), _d(r["sz"], "sz", positive=True)) for r in snap if str(r["side"]).upper() == "B"]
    asks = [(_d(r["px"], "px", positive=True), _d(r["sz"], "sz", positive=True)) for r in snap if str(r["side"]).upper() == "A"]
    bid, ask, trunc = _depth(bids, asks)
    with localcontext(_CTX):
        vol = sum((_d(r["px"], "px", positive=True) * _d(r["sz"], "sz", positive=True) for r in trade_rows
                   if str(r.get("coin")).upper() == coin and t_ms - VOLUME_WINDOW_MS <= int(r["time"]) < t_ms), _ZERO)
        cur_mark = _d(now_row["mark"], "ctx.mark", positive=True)
        prev_px = mark_px * _d(prev[-1]["mark"], "ctx.prev_mark", positive=True) / cur_mark
        oi_usd = _d(now_row["oi"], "ctx.oi", nonneg=True) * mark_px
    if vol <= 0 or oi_usd <= 0 or bid <= 0 or ask <= 0:
        raise O2AdapterError("NO_MARKET_CONTEXT", "zero_volume_oi_or_depth")
    return {
        "market": {"coin": coin, "mark_px": mark_px, "prev_mark_px": prev_px, "oi_usd": oi_usd, "volume_1h_usd": vol,
                   "bid_depth_1pct_usd": bid, "ask_depth_1pct_usd": ask, "ts_ms": t_ms},
        "provenance": {"source": "tape", "ctx_age_ms": t_ms - int(now_row["time"]), "ctx_clock": "receipt",
                       "momentum_ref_age_ms": t_ms - int(prev[-1]["time"]), "momentum_lookback_ms": MOMENTUM_LOOKBACK_MS,
                       "book_age_ms": t_ms - bt, "book_clock": "exchange", "cross_clock": True,
                       "depth_truncated": trunc, "volume_kind": "tape_trades_px_x_sz"},
    }


def market_context_from_hl(coin: str, t_ms: int, mark_px: Decimal, post: PostFn, clock: ClockFn) -> dict[str, Any]:
    """Live variant for a snapshot just taken: every receipt must be within LIVE_MAX_SKEW_MS after `t_ms`."""
    coin_u = coin.upper()
    receipts = []
    meta = post({"type": "metaAndAssetCtxs"})
    receipts.append(int(clock()))
    oi = None
    try:
        for u, cx in zip(meta[0]["universe"], meta[1]):
            if str(u.get("name")).upper() == coin_u:
                oi = _d(cx.get("openInterest"), "openInterest", nonneg=True)
    except (TypeError, KeyError, IndexError):
        raise O2AdapterError("NO_MARKET_CONTEXT", "ctx_shape") from None
    if oi is None:
        raise O2AdapterError("NO_MARKET_CONTEXT", "coin_not_listed")
    book = post({"type": "l2Book", "coin": coin})
    receipts.append(int(clock()))
    try:
        bids = [(_d(x["px"], "px", positive=True), _d(x["sz"], "sz", positive=True)) for x in book["levels"][0]]
        asks = [(_d(x["px"], "px", positive=True), _d(x["sz"], "sz", positive=True)) for x in book["levels"][1]]
    except (TypeError, KeyError, IndexError):
        raise O2AdapterError("NO_MARKET_CONTEXT", "book_shape") from None
    bid, ask, trunc = _depth(bids, asks)
    start = t_ms - VOLUME_WINDOW_MS - 60_000
    bars = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1m", "startTime": start, "endTime": t_ms}})
    receipts.append(int(clock()))
    if any(not 0 <= r - t_ms <= LIVE_MAX_SKEW_MS for r in receipts):
        raise O2AdapterError("NO_MARKET_CONTEXT", "live_reads_not_within_30s_of_snapshot")
    closed = []
    for bar in bars if isinstance(bars, list) else []:
        try:
            if int(bar["t"]) + 60_000 <= t_ms:                       # closed at or before the snapshot only
                closed.append((int(bar["t"]), _d(bar["c"], "c", positive=True), _d(bar["v"], "v", nonneg=True)))
        except (TypeError, KeyError, ValueError):
            raise O2AdapterError("NO_MARKET_CONTEXT", "candle_shape") from None
    closed.sort()
    if len(closed) < 2:
        raise O2AdapterError("NO_MARKET_CONTEXT", "no_closed_candles")
    last = closed[-1]
    ref = [b for b in closed if b[0] + 60_000 <= t_ms - MOMENTUM_LOOKBACK_MS]
    if not ref:
        raise O2AdapterError("NO_MARKET_CONTEXT", "momentum_reference_missing")
    with localcontext(_CTX):
        vol = sum((c * v for t, c, v in closed if t >= t_ms - VOLUME_WINDOW_MS), _ZERO)
        prev_px = mark_px * ref[-1][1] / last[1]
        oi_usd = oi * mark_px
    if vol <= 0 or oi_usd <= 0 or bid <= 0 or ask <= 0:
        raise O2AdapterError("NO_MARKET_CONTEXT", "zero_volume_oi_or_depth")
    return {
        "market": {"coin": coin_u, "mark_px": mark_px, "prev_mark_px": prev_px, "oi_usd": oi_usd, "volume_1h_usd": vol,
                   "bid_depth_1pct_usd": bid, "ask_depth_1pct_usd": ask, "ts_ms": t_ms},
        "provenance": {"source": "hl_info", "receipt_lag_ms": [r - t_ms for r in receipts], "cross_clock": False,
                       "momentum_lookback_ms": MOMENTUM_LOOKBACK_MS, "depth_truncated": trunc,
                       "volume_kind": "candle_v_x_close_approx", "momentum_kind": "candle_close_ratio_on_mark"},
    }


# --------------------------------------------------------------------------- engine run (pure)
def _o4_veto(alert: Mapping[str, Any] | None, coin: str, t_ms: int) -> tuple[bool, str]:
    if alert is None:
        return False, "NOT_AVAILABLE"
    stamp = alert.get("now_ms")
    tokens = alert.get("o4_vetoed_tokens")
    if type(stamp) is not int or not isinstance(tokens, list) or not 0 <= t_ms - stamp <= O4_ALERT_MAX_AGE_MS:
        return True, "INVALID_OR_STALE_FAIL_CLOSED"
    return coin.upper() in {str(t).upper() for t in tokens}, "FRESH"


def evaluate_snapshot_coin(doc: Mapping[str, Any], coin: str, context: Mapping[str, Any],
                           *, o4_alert: Mapping[str, Any] | None = None,
                           cfg: cr.O2CascadeConfig | None = None) -> dict[str, Any]:
    """Run the O2 engine on one (snapshot, coin) with its causal market context."""
    t_ms = doc["t_ms"]
    _, positions, notes = snapshot_positions(doc, coin)
    market = context["market"]
    veto, o4_state = _o4_veto(o4_alert, coin, t_ms)
    liq_map = cr.build_hl_liquidation_map(positions, market, t_ms, cfg)
    magnet = cr.evaluate_front_run_magnet(liq_map, market, t_ms, cfg, o4_self_defence_veto=veto)
    chain = cr.evaluate_ride_chain(liq_map, market, t_ms, cfg, o4_self_defence_veto=veto)
    return lrs._canonicalize(cr._canonicalize({
        "coin": coin.upper(), "t_ms": t_ms, "status": "OK", "conversion": notes,
        "market_context": context, "o4_alert": o4_state, "o4_self_defence_veto": veto,
        "o2_liquidation_map": liq_map, "o2_front_run_magnet": magnet, "o2_ride_chain": chain,
    }))


# --------------------------------------------------------------------------- tape I/O
def _tape_files(tape: Path, kind: str, start_ms: int, end_ms: int) -> list[Path]:
    from datetime import datetime, timezone
    out = []
    h = start_ms - start_ms % 3_600_000
    while h <= end_ms:
        dt = datetime.fromtimestamp(h / 1000, tz=timezone.utc)
        base = tape / kind / dt.strftime("%Y-%m-%d") / f"{dt:%H}"
        for ext in (".csv.gz", ".parquet"):
            if Path(str(base) + ext).is_file():
                out.append(Path(str(base) + ext))
                break
        h += 3_600_000
    return out


_TAPE_CACHE: dict[tuple[str, tuple[str, ...]], Any] = {}
_TAPE_CACHE_MAX = 12          # hour files kept in memory while a folder of snapshots is processed (read-only data)


def read_tape_rows(tape: Path, kind: str, start_ms: int, end_ms: int, coins: Sequence[str], cols: Sequence[str]) -> list[dict[str, Any]]:
    """Rows of one tape kind with start_ms <= time <= end_ms for the coins, numbers kept as exact strings. A torn file is skipped."""
    import pandas as pd
    want = {c.upper() for c in coins}
    rows: list[dict[str, Any]] = []
    for f in _tape_files(tape, kind, start_ms - 3_600_000, end_ms):
        key = (str(f), tuple(cols))
        d = _TAPE_CACHE.get(key)
        if d is None:
            try:
                d = (pd.read_csv(f, usecols=list(cols), dtype=str) if f.name.endswith(".csv.gz")
                     else pd.read_parquet(f, columns=list(cols)).astype(str))
            except (EOFError, OSError, ValueError, KeyError):
                continue
            d = d.assign(_coin=d["coin"].str.upper(), _t=pd.to_numeric(d["time"], errors="coerce"))
            if len(_TAPE_CACHE) >= _TAPE_CACHE_MAX:
                _TAPE_CACHE.pop(next(iter(_TAPE_CACHE)))
            _TAPE_CACHE[key] = d
        d = d[d["_coin"].isin(want) & (d["_t"] >= start_ms) & (d["_t"] <= end_ms)].drop(columns=["_coin", "_t"])
        for rec in d.to_dict("records"):
            rec["time"] = int(float(rec["time"])) if "." in rec["time"] else int(rec["time"])
            rows.append(rec)
    return rows


def tape_context(tape: Path, coin: str, t_ms: int, mark_px: Decimal) -> dict[str, Any]:
    ctx = read_tape_rows(tape, "ctx", t_ms - MOMENTUM_LOOKBACK_MS - CTX_MAX_AGE_MS, t_ms, [coin], ("time", "coin", "mark", "oi"))
    book = read_tape_rows(tape, "book", t_ms - BOOK_MAX_AGE_MS, t_ms, [coin], ("time", "coin", "side", "level", "px", "sz"))
    trades = read_tape_rows(tape, "trades", t_ms - VOLUME_WINDOW_MS, t_ms, [coin], ("time", "coin", "px", "sz"))
    return market_context_from_tape_rows(coin, t_ms, mark_px, ctx, book, trades)


# --------------------------------------------------------------------------- run over a snapshot folder
def _seal(doc: dict[str, Any], key: str) -> dict[str, Any]:
    doc[key] = lrs.sha256_canonical(doc)
    return doc


def processed_snapshots(rows_path: Path | None) -> set[str]:
    done: set[str] = set()
    if rows_path is None or not rows_path.is_file():
        return done
    for line in rows_path.read_text(encoding="utf-8").splitlines():
        try:
            done.add(json.loads(line)["snapshot"])
        except (ValueError, KeyError, TypeError):
            continue
    return done


def process_snapshot(path: Path, *, context_fn: Callable[[str, int, Decimal], dict[str, Any]],
                     o4_alert: Mapping[str, Any] | None = None, cfg: cr.O2CascadeConfig | None = None,
                     doc: Mapping[str, Any] | None = None) -> dict[str, Any]:
    doc = doc if doc is not None else load_snapshot(path)
    results = {}
    for coin in sorted(doc["map"]):
        try:
            mark, _, _ = snapshot_positions(doc, coin)
            ctx = context_fn(coin, doc["t_ms"], mark)
            results[coin.upper()] = evaluate_snapshot_coin(doc, coin, ctx, o4_alert=o4_alert, cfg=cfg)
        except O2AdapterError as exc:
            results[coin.upper()] = {"coin": coin.upper(), "t_ms": doc["t_ms"], "status": f"{exc.code}:{exc.args[0].split('] ', 1)[-1]}"}
        except cr.LiqDeskValidationError as exc:
            results[coin.upper()] = {"coin": coin.upper(), "t_ms": doc["t_ms"], "status": f"ENGINE_REJECTED:{str(exc)[:120]}"}
    out = lrs._canonicalize({"schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
                             "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING, "snapshot": path.name, "t_ms": doc["t_ms"],
                             "coins": results})
    return _seal(out, "snapshot_sha256")


def run_folder(snaps: Path, *, context_fn: Callable[[str, int, Decimal], dict[str, Any]],
               rows_path: Path | None = DEFAULT_ROWS_PATH, latest_path: Path | None = DEFAULT_LATEST_PATH,
               o4_alert: Mapping[str, Any] | None = None, limit: int = 0) -> dict[str, Any]:
    done = processed_snapshots(rows_path)
    todo = [p for p in sorted(snaps.glob("*.json.gz")) if p.name not in done]
    if limit:
        todo = todo[:limit]
    latest = None
    counts: dict[str, int] = {}
    for p in todo:
        try:
            out = process_snapshot(p, context_fn=context_fn, o4_alert=o4_alert)
        except (O2AdapterError, OSError, ValueError, EOFError) as exc:
            counts["SNAPSHOT_UNREADABLE"] = counts.get("SNAPSHOT_UNREADABLE", 0) + 1
            if rows_path is not None:
                code = exc.code if isinstance(exc, O2AdapterError) else type(exc).__name__
                lrs.append_jsonl_record(rows_path, _seal({"schema": ROW_SCHEMA, "snapshot": p.name, "coin": None,
                                                         "status": f"SNAPSHOT_UNREADABLE:{code}"}, "row_sha256"))
            continue
        for coin, res in out["coins"].items():
            st = str(res.get("status")).split(":")[0]
            counts[st] = counts.get(st, 0) + 1
            if rows_path is not None:
                row = {"schema": ROW_SCHEMA, "snapshot": p.name, "t_ms": out["t_ms"], "coin": coin, "status": res.get("status")}
                if res.get("status") == "OK":
                    lm = res["o2_liquidation_map"]
                    row.update({"nearest_dense_long": lm.get("nearest_dense_long"), "nearest_dense_short": lm.get("nearest_dense_short"),
                                "dense_long_count": lm.get("dense_long_count"), "dense_short_count": lm.get("dense_short_count"),
                                "momentum_pct": lm.get("momentum_pct"),
                                "magnet_action": res["o2_front_run_magnet"].get("action"),
                                "ride_chain_action": res["o2_ride_chain"].get("action"),
                                "o4_self_defence_veto": res["o4_self_defence_veto"],
                                "depth_truncated": res["market_context"]["provenance"]["depth_truncated"]})
                lrs.append_jsonl_record(rows_path, _seal(lrs._canonicalize(row), "row_sha256"))
        latest = out
    if latest is not None and latest_path is not None:
        lrs.write_json_atomic(latest_path, latest)
    return {"processed": len(todo), "skipped_already_logged": len(done), "status_counts": counts,
            "latest_snapshot": latest["snapshot"] if latest else None}


def verify_doc(doc: Any, key: str = "snapshot_sha256") -> bool:
    if not isinstance(doc, Mapping) or doc.get("live_order_capable", False) is not False:
        return False
    body = {k: v for k, v in doc.items() if k != key}
    try:
        return doc.get(key) == lrs.sha256_canonical(body)
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- fixture
FIXTURE_T_MS = 1_796_380_800_000  # 2026-12-04T12:00:00Z


def fixture_snapshot(t_ms: int = FIXTURE_T_MS) -> dict[str, Any]:
    """BTC at 60,000 with $3M of long liquidations 1.0-1.25 % below (bin -5) and a thin short side."""
    return {"t_ms": t_ms, "t_start_ms": t_ms - 40_000, "tape_trades": 1000, "addresses": 2000, "read_ok": 1990,
            "positions": 5000, "coins": ["BTC"], "bin_pct": 0.25, "span_pct": 15.0,
            "map": {"BTC": {"mark": 60000.0, "long": {"-5": 3000000.0, "-12": 400000.0}, "short": {"3": 90000.0},
                            "long_ntl": 9.0e7, "short_ntl": 8.0e7, "long_mapped": 3400000.0, "short_mapped": 90000.0,
                            "inverted": 0.0, "n": 5000}}}


def fixture_tape_rows(t_ms: int = FIXTURE_T_MS, *, prev_mark: str = "60300") -> tuple[list, list, list]:
    """ctx every 60 s from t-20 min (mark falls from prev_mark to 60000), a 20-level book at t-5 s, one trade a minute."""
    ctx, book, trades = [], [], []
    start = t_ms - 20 * 60_000
    for i in range(21):
        ts = start + i * 60_000
        mk = Decimal(prev_mark) + (Decimal("60000") - Decimal(prev_mark)) * Decimal(max(0, i - 5)) / Decimal(15)
        ctx.append({"time": ts - 500, "coin": "BTC", "mark": str(mk), "oi": "1000"})
        trades.append({"time": ts - 30_000, "coin": "BTC", "px": str(mk), "sz": "2"})
    for lvl in range(20):
        book.append({"time": t_ms - 5_000, "coin": "BTC", "side": "B", "level": lvl, "px": str(59999 - lvl * 30), "sz": "1"})
        book.append({"time": t_ms - 5_000, "coin": "BTC", "side": "A", "level": lvl, "px": str(60001 + lvl * 30), "sz": "1"})
    return ctx, book, trades


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Feed hl_liq_map snapshots into the O2 engine (paper only)")
    ap.add_argument("--snaps", default=str(DEFAULT_SNAPS))
    ap.add_argument("--tape", default=str(DEFAULT_TAPE))
    ap.add_argument("--rows", default=str(DEFAULT_ROWS_PATH))
    ap.add_argument("--latest", default=str(DEFAULT_LATEST_PATH))
    ap.add_argument("--o4-alert", default=None, help="an o4_alert_writer file to apply as the self-defence veto")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--fixture", action="store_true")
    a = ap.parse_args(argv)
    if a.fixture:
        ctx, book, trades = fixture_tape_rows()
        doc = fixture_snapshot()
        out = process_snapshot(Path("fixture.json.gz"), doc=doc,
                               context_fn=lambda c, t, m: market_context_from_tape_rows(c, t, m, ctx, book, trades))
        print(json.dumps({k: out["coins"]["BTC"].get(k) for k in ("status", "o2_front_run_magnet")}, indent=1, default=str))
        return 0
    alert = None
    if a.o4_alert:
        try:
            alert = json.loads(Path(a.o4_alert).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            alert = {"now_ms": None, "o4_vetoed_tokens": None}              # unreadable -> every coin vetoed (fail closed)
    tape = Path(a.tape)
    res = run_folder(Path(a.snaps), context_fn=lambda c, t, m: tape_context(tape, c, t, m),
                     rows_path=Path(a.rows), latest_path=Path(a.latest), o4_alert=alert, limit=a.limit)
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
