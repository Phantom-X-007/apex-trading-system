"""Hyperliquid books scored forward, with no capital. Rules are in docs/HL_EDGE.md, sections 5 and 6.

floor_carry    long spot, short perp on the five coins of cluster 44
hype_carry     the same on HYPE alone, the one pair with no bridge
rotation_calm  the same across every hedgeable pair, refusing coins with a recent violent day (cluster 50)
               All three are charged for keeping the short's margin. HLP and vaults are not scored.
hl_core        half binance_carry, half hype_carry: the one book that passed every gate (cluster 51). The day's targets go to hl_core_targets.json
binance_carry  rank by Binance funding, trade here. The live feed for Binance funding is unreachable from this connection, so the
               signal is rebuilt from Binance's published premium files, which appear a day later. Its entry is therefore one day late.

Each run re-simulates from the cached prices, so nothing stored can drift and a missed day is filled in later. Paper only: this module
places no orders of any kind.

W53 truth fixes at the producer: refresh_pairs() requires canonical spot tokens by default (an explicit require_canonical_spot=False
with the switch off is the only legacy path) and, whenever it does, refuses a pair whose refreshed spot/perp closes break the basis cap
(a spliced or depegged spot leg). The hedged-carry verdicts quarantine single-day glitches: a delta-hedged carry book cannot move more
than HEDGED_CARRY_MAX_ABS_DAILY_RET in one day, so such a record is POISONED_GLITCH_QUARANTINED, its compounded raw return is never
reported as clean carry, and a CANDIDATE on it is held at COLLECTING.
"""
from __future__ import annotations

import io
import json
import math
import os
import time
import tempfile
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from .. import forward_bars
from .. import http_keepalive as keepalive
from . import close_timing
from ..hl_data import post
from ..hl_edge import (PERP_TAKER_BP, RISK_UNIT, SLIP_LARGE_BP, SLIP_SMALL_BP, TARGET_VOL, balanced, carry_positions, delist_mask, delist_penalty, delist_pending,
                       universe)
from ..hl_search2 import CORE, MAX_RISE, PAIRS, fixed_with_margin, load_pairs, rotation_book
from ..portfolio import risk_parity

START = pd.Timestamp("2026-11-05")
STATE = Path("state/fund/hl_shadow")
LIVE = Path("data/hl/live")
VISION = "https://data.binance.vision/data/futures/um"
RUN_EVERY_H = 20
TOP = 50
WARMUP_DAYS = 45
INTEREST_8H = 1e-4
CLAMP_8H = 5e-4
CASH_HURDLE = 0.04
WATCH_DAYS, WATCH_BASE, WATCH_SHARE, WATCH_HYPE = 30, 180, 0.5, 0.055      # 5.5 % is the HYPE sleeve's own entry level
UNLOCK_SCALE = 3.83               # the median vol scale of the unlock book over its record
COIN_CAP = 0.05                    # cluster 141
WIDE_TOP = 100                     # cluster 126: carry_wide's list
WIDE_SCALE = 4.56                 # the median vol scale of that book over its record
STAGGER_SCALE = 3.75                # the same for the seven-weekday book, whose lower volatility takes a larger scale
SLEEVE_SCALE = 3.46                # the median vol scale of binance_carry over its record, used until it has 30 live days
MIN_LIVE_DAYS = 30
VOL_LOOKBACK = 90
CORE_MAX_DD = 0.10
TURBO_DD = 0.25
TURBO_MAX_DD = 0.25
CORE_WORST_DAY = -0.03
CORE_CAPITAL = 1.5                 # capital per unit of hedged notional in the HYPE sleeve
HISTORY_DAYS = 150                 # candles to keep: the trend rule looks back 120 days and would hold nothing on less
MULTI_START = pd.Timestamp("2026-11-07")     # registered before this day: no result for it had been seen
TREND_SCALE = 0.962                # the median vol scale of ts_trend over its record, until it has 30 live days
ACTIVE_SCALE = 1.139               # the same for hl_multi's active book
USDC_TOKEN = 0
ML_SCALE = 2.82                    # the median vol scale of xs_ml_net over its record, until it has 30 live days
PM_LEVELS = (("pm_core_10", 1.0), ("pm_core_15", 1.5), ("pm_core_20", 2.0))

# The original registered stack and its capped counterpart. stack_guard is the
# guarded comparator recorded alongside this family by xyz_shadow.
CANONICAL_FULL_STACK_VARIANTS = frozenset({"full_stack", "full_stack_c"})
ARCHIVED_NOISY_FULL_STACK_VARIANTS = frozenset({
    "full_stack_7", "full_stack_w", "full_stack_c2", "full_stack_u", "full_stack_u30",
    "full_stack_n", "full_stack_m", "full_stack_b", "full_stack_90", "full_stack_max", "stack_guard",
})
ROTATION_RESTATEMENT = "rotation_calm_restatement_seen_dates_NOT_EVIDENCE.parquet"
# W53: a long-spot / short-perp hedged carry book has no single day beyond this; one that does is a data glitch, not carry
HEDGED_CARRY_MAX_ABS_DAILY_RET = 0.10
HEDGED_CARRY_SUSPECT_ABS_DAILY_RET = 0.05     # above this (and at most the max) a day is a suspect spike, excluded from the clean return
DATA_INTEGRITY_CLEAN = "CLEAN"
DATA_INTEGRITY_MISSING = "MISSING_DAYS_FLAGGED"
DATA_INTEGRITY_SUSPECT = "SUSPECT_SPIKES_FLAGGED"
DATA_INTEGRITY_POISONED = "POISONED_GLITCH_QUARANTINED"


def select_full_stack_variants(results: dict, *, canonical_only: bool = False) -> dict:
    """Select comparable rows from the full-stack family (including xyz_shadow reports)."""
    names = CANONICAL_FULL_STACK_VARIANTS if canonical_only else CANONICAL_FULL_STACK_VARIANTS | ARCHIVED_NOISY_FULL_STACK_VARIANTS
    return {name: row for name, row in results.items() if name in names}


def rebuild_funding(premium: pd.Series) -> pd.Series:
    """Binance's published formula on hourly premium closes, as a rate per day. Uses the 8-hour form for every coin, since a coin's interval
    can change. Tracks real 7-day funding at 0.90 to 0.99 on 8-hour coins and 0.72 to 0.85 on 4-hour coins (checked on 2026-10)."""
    avg = premium.rolling(8, min_periods=4).mean()
    rate = avg + (INTEREST_8H - avg).clip(-CLAMP_8H, CLAMP_8H)
    return rate.groupby(rate.index.floor("D")).mean() * 3


def binance_symbol(coin: str) -> str:
    return f"1000{coin[1:]}USDT" if coin.startswith("k") else f"{coin}USDT"


IDENTITY_BAND = (0.8, 1.25)      # lane F (low): Binance's price for the mapped symbol must be within this ratio of Hyperliquid's


def same_market(coin: str, hl_close: float, day: pd.Timestamp, get: Callable = requests.get) -> Optional[bool]:
    """Whether binance_symbol(coin) is the same market as Hyperliquid's coin: its daily close on `day` within IDENTITY_BAND of Hyperliquid's
    (a k-coin is 1000 units on Binance and on Hyperliquid alike). None when Binance's close cannot be read: unknown, not a mismatch."""
    sym = binance_symbol(coin)
    try:
        r = get(f"{VISION}/daily/klines/{sym}/1d/{sym}-1d-{day.date()}.zip", timeout=30)
        if r.status_code != 200:
            return None
        z = zipfile.ZipFile(io.BytesIO(r.content))
        t = pd.read_csv(z.open(z.namelist()[0]), header=None)
        bn = float(t.iloc[-1, 4])
    except Exception:
        return None
    if not (hl_close > 0 and bn > 0):
        return None
    return IDENTITY_BAND[0] <= bn / hl_close <= IDENTITY_BAND[1]


IDENTITY_DAYS = 7               # a coin's identity check is kept this long (lane F review: one Binance read per coin a week, not a run)


def checked_market(coin: str, hl_close: float, day: pd.Timestamp, today: pd.Timestamp, root: Path, get: Callable = requests.get) -> Optional[bool]:
    """same_market, cached per coin in <root>/premium/identity.json for IDENTITY_DAYS. An unknown answer (None) is not cached."""
    p = Path(root) / "premium" / "identity.json"
    try:
        seen = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    e = seen.get(coin)
    if isinstance(e, dict) and today - pd.Timestamp(e.get("checked", "1970-01-01")) < pd.Timedelta(days=IDENTITY_DAYS):
        return bool(e.get("ok"))
    ok = same_market(coin, hl_close, day, get)
    if ok is not None:
        seen[coin] = {"checked": str(today.date()), "ok": ok}
        try:
            from ..fsutil import replace_retry
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(seen), encoding="utf-8")
            replace_retry(tmp, p)
        except OSError:
            pass
    return ok


def premium_day(symbol: str, day: pd.Timestamp, get: Callable = requests.get) -> Optional[pd.Series]:
    d = str(day.date())
    r = get(f"{VISION}/daily/premiumIndexKlines/{symbol}/1h/{symbol}-1h-{d}.zip", timeout=30)
    if r.status_code != 200:
        return None
    z = zipfile.ZipFile(io.BytesIO(r.content))
    t = pd.read_csv(z.open(z.namelist()[0]))
    t.columns = [c.lower() for c in t.columns]
    return pd.Series(t["close"].astype(float).values, index=pd.to_datetime(t["open_time"], unit="ms"))


def _merge(path: Path, new: pd.DataFrame) -> pd.DataFrame:
    """Cached rows topped up with new ones. Lane F, F-3: written whole (temp file and replace), and a cache file that cannot be read is moved
    aside and rebuilt from what is fetched now, instead of failing the run every hour."""
    from ..fsutil import read_parquet_or_aside, write_parquet
    old = read_parquet_or_aside(path)
    if old is not None:
        new = pd.concat([old, new])
    new = new[~new.index.duplicated(keep="last")].sort_index()
    write_parquet(new, path)
    return new


def _candles(coin: str, start_ms: int, now_ms: int, fetch: Callable) -> pd.DataFrame:
    rows = fetch({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": start_ms, "endTime": now_ms}})
    if not rows:
        return pd.DataFrame(columns=["c", "v", "h", "l"], dtype=float)
    d = pd.DataFrame({k: [float(r[k]) for r in rows] for k in "cvhl"}, index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    return d[d.index < pd.Timestamp(now_ms, unit="ms").floor("D")]            # closed days only


def _funding(coin: str, start_ms: int, now_ms: int, fetch: Callable) -> pd.DataFrame:
    rows, t = [], start_ms
    while t < now_ms:
        b = fetch({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
        if not b:
            break
        rows += b
        if len(b) < 500:
            break
        t = b[-1]["time"] + 1
    if not rows:                                                  # a time index even when empty: funding_daily floors it
        return pd.DataFrame({"rate": pd.Series(dtype=float)}, index=pd.DatetimeIndex([]))
    return pd.DataFrame({"rate": [float(r["fundingRate"]) for r in rows]}, index=pd.to_datetime([r["time"] for r in rows], unit="ms"))


def save_daily(path: Path, new: pd.DataFrame) -> pd.DataFrame:
    """Append newer dates only, return the stored record used by the verdict.

    Cache re-simulation is diagnostic; it must not revise an already published day.
    A shared OS lock releases on a crash. Unique temporary files prevent torn output.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / "daily.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            old = pd.read_parquet(path) if path.exists() else new.iloc[:0]
            tail = new[new.index > old.index.max()] if len(old) else new
            if not len(tail) and path.exists():
                return old
            merged = pd.concat([old, tail]) if len(old) else tail
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                merged.to_parquet(tmp)
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
            return merged
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def pairs_not_priced(data: Dict[str, pd.DataFrame], coins: Tuple[str, ...]) -> Optional[str]:
    """Pure. Why a book built on these spot pairs cannot be scored this run, or None. Empty coins: the book reads every priced pair, so it
    needs at least one."""
    if not coins:
        return None if data else "no spot pair priced this run (see spot_pairs_refused)"
    gone = [c for c in coins if c not in data]
    return f"spot pair not priced this run: {', '.join(gone)} (see spot_pairs_refused)" if gone else None


# A book whose rule was changed after its record was seen restarts its forward record on this day: nothing earlier is written to its daily
# file again. rotation_calm: its record was quarantined on 2026-11-30 (XMR1 spot splice), and the canonical-universe rule that replaces it
# was merged on 2026-12-02 (W53, #469), so every earlier day is a restatement over seen dates (restate_rotation_calm), never forward evidence.
FORWARD_RESTART: Dict[str, pd.Timestamp] = {"rotation_calm": pd.Timestamp("2026-12-02")}


def forward_start(state: Path, name: str) -> pd.Timestamp:
    """The first day `name` may write to its daily file. START, or later when the book restarted: a FORWARD_RESTART entry, or a quarantined
    record (`<name>_daily.parquet.poisoned_<YYYY-MM-DD>` in state), after which only days past the quarantine date are forward. Without this
    a run that finds the daily file gone re-simulates the book from START and stores the quarantined span as if it were forward record."""
    start = START
    if name in FORWARD_RESTART:
        start = max(start, FORWARD_RESTART[name])
    for p in Path(state).glob(f"{name}_daily.parquet.poisoned_*"):
        try:
            day = pd.Timestamp(p.name.rsplit("poisoned_", 1)[1][:10])
        except ValueError:
            continue
        start = max(start, day + pd.Timedelta(days=1))
    return start


# ------------------------------------------------------------------------------------------------ hedged carry
def _spot_markets_from(spot: dict, sctx: list) -> Tuple[Dict[str, str], Dict[str, float]]:
    """(most traded USDC market of each spot token, {spot_token: mid/mark px from sctx})."""
    tok = {t["index"]: t["name"] for t in spot["tokens"]}
    vol = {x["coin"]: float(x.get("dayNtlVlm", 0)) for x in sctx}
    px_by_mkt: Dict[str, float] = {}
    for x in sctx:
        raw_px = x.get("midPx") if x.get("midPx") is not None else x.get("markPx")
        try:
            v = float(raw_px)
            if math.isfinite(v) and v > 0:
                px_by_mkt[x["coin"]] = v
        except (TypeError, ValueError):
            pass
    best: Dict[str, str] = {}
    for u in spot["universe"]:
        if tok[u["tokens"][1]] == "USDC" and vol.get(u["name"], 0) > vol.get(best.get(tok[u["tokens"][0]], ""), -1):
            best[tok[u["tokens"][0]]] = u["name"]
    spot_mids = {t: px_by_mkt[m] for t, m in best.items() if m in px_by_mkt}
    return best, spot_mids


def spot_markets(fetch: Callable) -> Dict[str, str]:
    """Most traded USDC market of each spot token."""
    spot, sctx = fetch({"type": "spotMetaAndAssetCtxs"})
    return _spot_markets_from(spot, sctx)[0]


# ------------------------------------------------------------------------------------------------ audit S10: spot identity
SPOT_IDENTITY_FILE = "spot_identity.json"
SPOT_IDENTITY_VERSION = 1


def spot_identity_snapshot(pairs: Dict[str, str], spot: dict, sctx: list) -> Dict[str, dict]:
    """Pure. Who each (perp -> spot token name) pair resolves to in this spotMetaAndAssetCtxs, in the venue's own identifiers, not just a name:
    token index and tokenId, fullName, isCanonical, the USDC market chosen (`@N`, as _spot_markets_from picks it: the most traded) and every USDC
    market the token has. `same_name_tokens` > 1 means a name no longer names one token. A pair that cannot be resolved has None fields."""
    toks = [t for t in (spot.get("tokens") or []) if isinstance(t, dict)]
    usdc = {t.get("index") for t in toks if t.get("name") == "USDC"}
    market, _ = _spot_markets_from(spot, sctx)
    snap: Dict[str, dict] = {}
    for perp, name in pairs.items():
        same = [t for t in toks if t.get("name") == name]
        t = same[0] if len(same) == 1 else None
        idx = t.get("index") if t else None
        usdc_markets = sorted(u["name"] for u in spot.get("universe") or []
                              if idx is not None and len(u.get("tokens", ())) == 2 and u["tokens"][0] == idx and u["tokens"][1] in usdc)
        snap[perp] = {"token": name, "token_index": idx, "token_id": t.get("tokenId") if t else None,
                      "full_name": t.get("fullName") if t else None, "is_canonical": (bool(t.get("isCanonical")) if t else None),
                      "market": market.get(name) if t else None, "usdc_markets": usdc_markets, "same_name_tokens": len(same)}
    return snap


def check_spot_identity(snapshot: Dict[str, dict], pinned: Dict[str, dict]) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """Pure. (blocking, advisory) reasons per perp. BLOCKING, whatever the switch: the pair cannot be priced from one instrument (token absent,
    name shared by several tokens, no USDC market) or is no longer the instrument it was first priced from (token index/tokenId or the chosen
    market differs from the pin), which would splice two instruments' candles into one series. ADVISORY: a token that is not canonical
    (`CANONICAL_SPOT_ONLY` is what rejects those) or whose fullName changed. A pair without a pin yet has nothing to differ from."""
    blocking: Dict[str, List[str]] = {}
    advisory: Dict[str, List[str]] = {}
    for perp, now in snapshot.items():
        bad: List[str] = []
        note: List[str] = []
        if now["same_name_tokens"] == 0:
            bad.append(f"{now['token']}: absent from spotMeta")
        elif now["same_name_tokens"] > 1:
            bad.append(f"{now['token']}: {now['same_name_tokens']} spot tokens share this name")
        elif not now["usdc_markets"] or not now["market"]:
            bad.append(f"{now['token']}: no USDC market")
        else:
            was = pinned.get(perp) if isinstance(pinned, dict) else None
            if isinstance(was, dict):
                if was.get("token_index") is not None and was["token_index"] != now["token_index"]:
                    bad.append(f"{now['token']}: token index changed {was['token_index']} -> {now['token_index']}")
                if was.get("token_id") and now["token_id"] and was["token_id"] != now["token_id"]:
                    bad.append(f"{now['token']}: tokenId changed {was['token_id']} -> {now['token_id']}")
                if was.get("market") and was["market"] != now["market"]:
                    bad.append(f"{now['token']}: priced market changed {was['market']} -> {now['market']}")
                if was.get("full_name") and now["full_name"] and was["full_name"] != now["full_name"]:
                    note.append(f"{now['token']}: fullName changed {was['full_name']!r} -> {now['full_name']!r}")
            if now["is_canonical"] is not True:
                note.append(f"{now['token']}: non-canonical spot token ({now['full_name'] or 'third-party bridge'})")
        if bad:
            blocking[perp] = bad
        if note:
            advisory[perp] = note
    return blocking, advisory


def verify_spot_pairs(pairs: Dict[str, str], spot: dict, sctx: list, root: Path, now_ms: int = 0) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """snapshot -> check against <root>/spot_identity.json -> pin what is seen for the first time (and is not blocked) -> record the result in
    the file as `last`. Returns (blocking, advisory). A pin is never moved by a refresh: a pair whose identity changed stays blocked until
    `repin_spot_identity` is called on purpose. An unreadable file falls back to its .bak, then to no pins (everything re-pinned)."""
    from ..fsutil import read_json_safe, write_durable
    path = Path(root) / SPOT_IDENTITY_FILE
    rec = read_json_safe(path, default={})
    pinned = rec.get("pinned") if isinstance(rec, dict) and isinstance(rec.get("pinned"), dict) else {}
    snap = spot_identity_snapshot(pairs, spot, sctx)
    blocking, advisory = check_spot_identity(snap, pinned)
    pins = dict(pinned)
    for perp, now in snap.items():
        if perp not in blocking and perp not in pins:
            pins[perp] = {k: now[k] for k in ("token", "token_index", "token_id", "full_name", "market")}
    out = {"version": SPOT_IDENTITY_VERSION, "pinned": pins,
           "last": {"as_of_ms": int(now_ms), "blocking": blocking, "advisory": advisory}}
    if out != rec:
        try:
            Path(root).mkdir(parents=True, exist_ok=True)
            write_durable(path, out)
        except OSError:
            pass                       # the check still stands for this run; the pin is made on the next
    return blocking, advisory


def repin_spot_identity(root: Path, perps: Optional[List[str]] = None) -> List[str]:
    """Owner action: forget the pin of `perps` (all when None) so the next refresh pins what the venue lists now. Returns the perps forgotten."""
    from ..fsutil import read_json_safe, write_durable
    path = Path(root) / SPOT_IDENTITY_FILE
    rec = read_json_safe(path, default={})
    pinned = dict(rec.get("pinned") or {}) if isinstance(rec, dict) else {}
    gone = [p for p in (list(pinned) if perps is None else perps) if p in pinned]
    for p in gone:
        del pinned[p]
    if gone:
        write_durable(path, {**rec, "pinned": pinned})
    return gone


def canonical_spot_filter(
    pairs: Dict[str, str],
    fetch: Callable,
    base_frames: Optional[Dict[str, pd.DataFrame]] = None,
    *,
    max_basis_abs: Optional[float] = None,
    require_canonical: bool = True,
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str]]:
    """Audit S10: filter spot-perp pairs through apex.risk_guardrails.filter_canonical_spot_pairs to reject non-canonical
    wrapped tokens (e.g. XMR1 Wagyu.xyz) and basis depegs. Returns (accepted_pairs, rejected_reasons, spot_market_map)."""
    from ..live import oms_switches as sw
    from ..risk_guardrails import filter_canonical_spot_pairs
    spot, sctx = fetch({"type": "spotMetaAndAssetCtxs"})
    market, spot_mids = _spot_markets_from(spot, sctx)
    try:
        all_mids = fetch({"type": "allMids"}) or {}
    except Exception:
        all_mids = {}
    perp_mids: Dict[str, float] = {}
    for perp, tok in pairs.items():
        raw_p = all_mids.get(perp) if isinstance(all_mids, dict) else None
        try:
            pm = float(raw_p) if raw_p is not None else None
        except (TypeError, ValueError):
            pm = None
        if (pm is None or not math.isfinite(pm) or pm <= 0) and base_frames and perp in base_frames and len(base_frames[perp]):
            pm = float(base_frames[perp]["perp"].iloc[-1])
        if pm is not None and math.isfinite(pm) and pm > 0:
            perp_mids[perp] = pm
        if tok not in spot_mids:
            mkt = market.get(tok)
            raw_s = all_mids.get(mkt) if (mkt and isinstance(all_mids, dict)) else None
            try:
                sm = float(raw_s) if raw_s is not None else None
            except (TypeError, ValueError):
                sm = None
            if (sm is None or not math.isfinite(sm) or sm <= 0) and base_frames and perp in base_frames and len(base_frames[perp]):
                sm = float(base_frames[perp]["spot"].iloc[-1])
            if sm is not None and math.isfinite(sm) and sm > 0:
                spot_mids[tok] = sm
    cap = sw.SPOT_MAX_BASIS_ABS if max_basis_abs is None else float(max_basis_abs)
    accepted, rejected = filter_canonical_spot_pairs(
        pairs, spot, perp_mids, spot_mids, max_basis_abs=cap, require_canonical=require_canonical
    )
    return accepted, rejected, market


def spot_series_break(frame: pd.DataFrame, since: pd.Timestamp, max_basis_abs: float) -> Optional[str]:
    """Pure. Why a pair's spot leg cannot be trusted over the rows from `since`: a missing, non-finite or non-positive close, or a close
    whose spot/perp basis exceeds max_basis_abs (a spliced instrument or a depeg: XMR1 at 0.5 against a 350 perp). None when every row holds."""
    w = frame[frame.index >= since] if len(frame) else frame
    for t, sp, pp in zip(w.index, w["spot"], w["perp"]):
        try:
            s, p = float(sp), float(pp)
        except (TypeError, ValueError):
            return f"unreadable close on {pd.Timestamp(t).date()}"
        if not (math.isfinite(s) and math.isfinite(p)) or s <= 0 or p <= 0:
            return f"missing or non-positive close on {pd.Timestamp(t).date()}"
        if abs(s / p - 1.0) > max_basis_abs:
            return f"spot/perp basis {s / p - 1.0:+.2%} on {pd.Timestamp(t).date()} breaks the {max_basis_abs:.0%} cap"
    return None


def refresh_pairs(now_ms: int, fetch: Callable, root: Path = LIVE / "pairs", *,
                  require_canonical_spot: bool = True, rejected: Optional[Dict[str, str]] = None) -> Dict[str, pd.DataFrame]:
    """The research files extended with recent days, so positions on the first forward day are what the rules would really hold.

    W53: canonical spot is required by default (require_canonical_spot=False is honoured only while the CANONICAL_SPOT_ONLY switch is off).
    When it is required, a pair whose refreshed spot/perp closes break the basis cap is not priced either. `rejected`, when given, is filled
    with {perp: reason} for every pair refused here (identity, canonical filter or series break)."""
    from ..live import oms_switches as sw
    base = load_pairs(quiet=True)
    meta: dict = {}

    def once(body: dict):                  # one spotMetaAndAssetCtxs read serves the identity check, the filter and the market map
        if body.get("type") != "spotMetaAndAssetCtxs":
            return fetch(body)
        if "m" not in meta:
            meta["m"] = fetch(body)
        return meta["m"]

    pair_map = {perp: PAIRS[perp] for perp in base if perp in PAIRS}
    spot_meta, spot_ctx = once({"type": "spotMetaAndAssetCtxs"})
    blocking, _ = verify_spot_pairs(pair_map, spot_meta, spot_ctx, root, now_ms)     # audit S10, any switch: a changed or unresolvable instrument is not priced
    canonical = bool(sw.CANONICAL_SPOT_ONLY or require_canonical_spot)
    why: Dict[str, str] = {}
    if canonical:
        accepted, refused, market = canonical_spot_filter(pair_map, once, base)
        allowed = set(accepted)
        why.update(refused)
    else:
        market = spot_markets(once)
        allowed = set(base)
    for perp, reasons in blocking.items():
        why[perp] = "; ".join(reasons)
    allowed -= set(blocking)
    window = pd.Timestamp(now_ms, unit="ms") - pd.Timedelta(days=30)
    start = int(window.timestamp() * 1000)
    out = {}
    for perp, old in base.items():
        if perp not in allowed:
            why.setdefault(perp, "not a priced pair")
            continue
        tok = PAIRS[perp]
        sp = _merge(root / f"{tok}_spot.parquet", _candles(market[tok], start, now_ms, fetch))
        pp = _merge(root / f"{perp}_perp.parquet", _candles(perp, start, now_ms, fetch))
        fu = _merge(root / f"{perp}_funding.parquet", _funding(perp, start, now_ms, fetch))["rate"]
        new = pd.DataFrame({"spot": sp["c"], "usd": sp["c"] * sp["v"], "perp": pp["c"], "h": pp["h"], "l": pp["l"]}).dropna()
        d = pd.concat([old[old.index < pd.Timestamp(now_ms, unit="ms").floor("D")], new])
        d = d[~d.index.duplicated(keep="last")].sort_index()
        f = pd.concat([old.attrs["funding"], fu])
        d.attrs["funding"] = f[~f.index.duplicated(keep="last")].sort_index()
        if canonical:                                      # W53: identity continuity of the series that will be scored, not only of today's meta
            broke = spot_series_break(d, window.floor("D"), float(sw.SPOT_MAX_BASIS_ABS))
            if broke:
                why[perp] = f"{tok}: {broke}"
                continue
        out[perp] = d
    if rejected is not None:
        rejected.update({p: r for p, r in why.items() if p not in out})
    return out


# ------------------------------------------------------------------------------------------------ binance carry
def carry_weights(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, days: Tuple[int, ...] = (0,), top: int = TOP, floor: float = 5e5,
                  delist_exit: bool = True) -> pd.DataFrame:
    """Top and bottom third of the 50 largest, volatility-normalised, rebalanced on the given weekdays: Mondays, or all seven at a seventh each (cluster 98). `signal` is already what was known at each close."""
    elig, _ = universe(V, top, floor)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(signal.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    w = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in days) / len(days)
    # HL_EDGE 95 (FOUNDRY audit 2026-11-18): forward (delist_exit, the default here) holds only on what is known that day; a coin whose data
    # stops is closed on the first day without it, at its last price, at that day's cost plus hl_edge.DELIST_PENALTY_BP (carry_score). Until
    # then the weight the day before the data stopped was zeroed with hindsight, at normal cost, which rewrote a day already frozen and so
    # the exit was never charged in the stored record. Research passes delist_exit=False for the backtests as they were.
    return w.where(delist_mask(P, delist_exit), 0.0)


def carry_score(w: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, start: pd.Timestamp = START, delist_exit: bool = True,
                listed=None) -> pd.DataFrame:
    """listed: the venue's current list (refresh_carry sets it, also as P.attrs["listed"]). A held coin's stop is confirmed when it is not on it
    or has no price on hl_edge.DELIST_CONFIRM_ROWS trailing rows; a single missing newest price of a listed coin holds the day back (raises)."""
    listed = listed if listed is not None else P.attrs.get("listed")
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    _, large = universe(V, TOP, 5e5)
    bp = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns) + PERP_TAKER_BP
    funding = F.reindex_like(held)
    missing = held.ne(0) & ~np.isfinite(funding)
    if delist_exit:                                    # no price that day: closed at the last price (a gap, or data stopped: penalised)
        pending = delist_pending(held, P, listed)
        pending = pending.loc[pending.index >= start]
        if pending.any().any():                        # one missing newest price of a listed coin: a fetch, not yet a stop. The day waits
            raise ValueError("newest price missing for held " + ",".join(pending.columns[pending.any()]) + ": the day is held back")
        missing &= P.reindex_like(held).notna()
    missing = missing.loc[missing.index >= start]
    if missing.any().any():
        raise ValueError("missing held-day funding for " + ",".join(missing.columns[missing.any()]))
    out = pd.DataFrame({"gross": (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1), "fund": (held * F.reindex_like(held).fillna(0.0)).sum(axis=1),
                        "cost": (change * bp * 1e-4).sum(axis=1) + (delist_penalty(held, P, listed=listed) if delist_exit else 0.0),
                        "gross_exposure": held.abs().sum(axis=1)})
    out["net"] = out["gross"] - out["fund"] - out["cost"]
    return out[out.index >= start]


def funding_daily(hourly: pd.Series) -> pd.Series:
    """A closed-day funding total needs all 24 distinct finite hourly settlements."""
    hourly = hourly.replace([np.inf, -np.inf], np.nan)
    hourly = hourly.groupby(hourly.index.floor("h")).last()
    groups = hourly.groupby(hourly.index.floor("D"))
    return groups.sum(min_count=24).where(groups.count() == 24)


def carry_universes(V: pd.DataFrame, now: pd.Timestamp, root: Path, count: int = TOP + 15) -> Tuple[pd.DataFrame, dict]:
    """Freeze the collection list per closed signal day; legacy reconstruction is explicitly labelled.

    Historical lists cannot be observed retrospectively. They use only that day's cached closed
    volumes, never the latest rank, and remain diagnostics rather than a forward performance record.
    """
    folder = Path(root) / "carry_universes"
    folder.mkdir(parents=True, exist_ok=True)
    adv = V.fillna(0.0).rolling(30, min_periods=10).mean()
    mask = pd.DataFrame(False, index=V.index, columns=V.columns)
    audit = {"observed_days": 0, "reconstructed_days": 0, "latest_day": None}
    today = now.floor("D")
    for day, values in adv.iterrows():
        if day >= today or not values.notna().any():
            continue
        path = folder / f"{day:%Y-%m-%d}.json"
        if not path.exists():
            source = "observed_closed_volume" if day == today - pd.Timedelta(days=1) else "cached_volume_reconstruction"
            record = {"day": str(day.date()), "captured_at": now.isoformat(), "source": source,
                      "coins": list(values.dropna().sort_values(ascending=False, kind="stable").index[:count])}
            # Publish a complete file without replacing a competing tick's observation.
            fd, tmp_name = tempfile.mkstemp(dir=folder, suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(record, f, indent=1)
                    f.flush()
                    os.fsync(f.fileno())
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    pass
                except OSError:
                    # No hard links on this filesystem: publish the complete temp file
                    # by atomic rename, and only if no tick has saved the day already.
                    if not path.exists():
                        os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["day"] != str(day.date()) or not isinstance(record["coins"], list):
            raise ValueError(f"invalid carry universe: {path}")
        cols = mask.columns.intersection(record["coins"])
        mask.loc[day, cols] = True
        audit["observed_days" if record["source"] == "observed_closed_volume" else "reconstructed_days"] += 1
        audit["latest_day"] = record["day"]
    return mask, audit


def refresh_carry(now: pd.Timestamp, fetch: Callable, get: Callable = requests.get, root: Path = LIVE) -> Dict[str, pd.DataFrame]:
    now_ms = int(now.timestamp() * 1000)
    meta = fetch({"type": "meta"})
    listed = {u["name"] for u in meta["universe"] if not u.get("isDelisted")}
    coins = sorted(listed | {p.stem for p in (root / "d1").glob("*.parquet")})
    start = int((now - pd.Timedelta(days=HISTORY_DAYS)).timestamp() * 1000)
    close, vol = {}, {}
    for c in coins:
        d = _merge(root / "d1" / f"{c}.parquet", _candles(c, start, now_ms, fetch))
        if len(d):
            close[c], vol[c] = d["c"], d["c"] * d["v"]
    P, V = pd.concat(close, axis=1).sort_index(), pd.concat(vol, axis=1).sort_index()
    membership, provenance = carry_universes(V, now, root)
    wanted = list(membership.columns[membership.iloc[-1]])
    today = now.floor("D")
    from ..fsutil import read_parquet_or_aside
    sig = {}
    mismatched = []
    for c in wanted:
        path = root / "premium" / f"{c}.parquet"
        seen = P[c].dropna() if c in P else pd.Series(dtype=float)
        seen = seen[seen.index <= today - pd.Timedelta(days=2)]       # Binance's daily file appears about a day later
        if len(seen) and checked_market(c, float(seen.iloc[-1]), seen.index[-1], today, root, get) is False:
            mismatched.append(c)                                  # another market under the same ticker: its premium is not this coin's
            continue
        have = read_parquet_or_aside(path)                        # lane F review: a torn cache is moved aside and rebuilt
        have = have if have is not None else pd.DataFrame(columns=["p"], dtype=float)
        got = []
        for k in range(1, 11):                                    # the file for a day appears about a day later
            day = today - pd.Timedelta(days=k)
            if len(have) and (have.index.floor("D") == day).sum() >= 24:
                continue
            s = premium_day(binance_symbol(c), day, get)
            if s is not None:
                got.append(s)
        if got:
            have = _merge(path, pd.concat(got).to_frame("p"))
        if len(have):
            sig[c] = rebuild_funding(have["p"])
    # A coin leaving today's collection list keeps its previously recorded premium history.
    for c in P.columns.difference(list(sig) + mismatched):
        path = root / "premium" / f"{c}.parquet"
        have = read_parquet_or_aside(path)
        if have is not None and len(have):
            sig[c] = rebuild_funding(have["p"])
    B = pd.concat(sig, axis=1).reindex(P.index) if sig else pd.DataFrame(index=P.index)
    known = B.rolling(7, min_periods=5).sum().shift(1)            # at a day's close, that day's premium file has not been published yet
    F = {}
    for c in P.columns:
        path = root / "funding" / f"{c}.parquet"
        since = int((min(now - pd.Timedelta(days=12), START - pd.Timedelta(days=1))).timestamp() * 1000)    # a new cache covers every scored day
        cached = read_parquet_or_aside(path)                      # a run missed for longer than 12 days resumes from its cache, not leaving a hole
        if cached is not None and len(cached):
            since = min(since, int(cached.index.max().timestamp() * 1000) + 1)
        f = _merge(path, _funding(c, since, now_ms, fetch))["rate"]
        F[c] = funding_daily(f)
        last = P[c].last_valid_index()
        if c not in listed and last is not None and len(f) and not np.isfinite(F[c].get(last, np.nan)):
            day = f[f.index.floor("D") == last]                   # settlements stop at a delisting: its last priced day pays what the venue settled
            F[c] = pd.concat([F[c].drop(last, errors="ignore"), pd.Series([float(day.groupby(day.index.floor("h")).last().sum())], index=[last])]).sort_index()
    F = pd.concat(F, axis=1).reindex(index=P.index, columns=P.columns)
    P.attrs["listed"] = sorted(listed)                            # HL_EDGE 95: a coin off the venue's list has stopped (carry_score)
    provenance["binance_symbol_mismatch"] = mismatched           # lane F: premium not used, the coin has no signal from it
    provenance["funding_missing_latest"] = list(F.columns[F.iloc[-1].isna() & P.iloc[-1].notna()])
    return {"P": P, "V": V * 1.0, "signal": (-known).reindex(columns=P.columns).where(membership), "F": F, "listed": sorted(listed),
            "carry_provenance": provenance}


# ------------------------------------------------------------------------------------------------ verdicts
def _as_daily_series(daily) -> pd.Series:
    """A daily record as a float Series: a one-column (or `net`) DataFrame is reduced to that column, so every reduction below is a
    scalar (float() on a one-element Series is deprecated in pandas and was the FutureWarning in _floor)."""
    if isinstance(daily, pd.DataFrame):
        daily = daily["net"] if "net" in daily.columns else daily.iloc[:, 0]
    if not isinstance(daily, pd.Series):
        daily = pd.Series(daily, dtype=float)
    return pd.to_numeric(daily, errors="coerce").astype(float)


def _day_label(t) -> str:
    try:
        return str(pd.Timestamp(t).date())
    except (TypeError, ValueError):
        return str(t)


def hedged_carry_glitch_guard(daily) -> dict:
    """Pure. Quarantines single-day glitches and preserves missing/non-finite day integrity metadata.
    A day beyond HEDGED_CARRY_MAX_ABS_DAILY_RET or non-finite (+/-Inf) makes the record POISONED_GLITCH_QUARANTINED;
    a day beyond HEDGED_CARRY_SUSPECT_ABS_DAILY_RET (and within the max) is a suspect spike (SUSPECT_SPIKES_FLAGGED);
    missing (NaN) days are preserved in missing_days / missing_days_count and flag MISSING_DAYS_FLAGGED when no
    glitch/suspect day is present. Every flagged or missing day is left out of clean_return_excluding_glitches;
    the stored record itself is never changed."""
    raw = _as_daily_series(daily)
    missing = raw[raw.isna()]
    nonfinite = raw[~raw.isna() & ~np.isfinite(raw)]
    finite = raw[np.isfinite(raw)]
    hard = finite[finite.abs() > HEDGED_CARRY_MAX_ABS_DAILY_RET]
    soft = finite[(finite.abs() > HEDGED_CARRY_SUSPECT_ABS_DAILY_RET) & (finite.abs() <= HEDGED_CARRY_MAX_ABS_DAILY_RET)]
    clean = finite[finite.abs() <= HEDGED_CARRY_SUSPECT_ABS_DAILY_RET]
    hard_all = pd.concat([hard, nonfinite]).sort_index()
    missing_days = [_day_label(t) for t in missing.index]
    nonfinite_days = [_day_label(t) for t in nonfinite.index]
    flagged_returns: Dict[str, object] = {
        _day_label(t): round(float(v), 6) for t, v in pd.concat([hard, soft]).sort_index().items()
    }
    for t in nonfinite.index:
        flagged_returns[_day_label(t)] = "NON_FINITE"
    if len(hard_all):
        status = DATA_INTEGRITY_POISONED
    elif len(soft):
        status = DATA_INTEGRITY_SUSPECT
    elif len(missing):
        status = DATA_INTEGRITY_MISSING
    else:
        status = DATA_INTEGRITY_CLEAN
    return {"data_integrity": status,
            "flagged_glitch_days": [_day_label(t) for t in hard_all.index],
            "flagged_suspect_days": [_day_label(t) for t in soft.index],
            "flagged_day_returns": flagged_returns,
            "missing_days": missing_days,
            "missing_days_count": int(len(missing)),
            "nonfinite_days": nonfinite_days,
            "observed_days": int(len(raw)),
            "clean_return_excluding_glitches": round(float((1 + clean).prod() - 1), 5) if len(clean) else 0.0,
            "clean_days": int(len(clean)),
            "glitch_max_abs_daily_ret": HEDGED_CARRY_MAX_ABS_DAILY_RET,
            "glitch_suspect_abs_daily_ret": HEDGED_CARRY_SUSPECT_ABS_DAILY_RET}


def _quarantine(out: dict, daily: pd.Series, hurdle: Optional[float] = None) -> dict:
    """Attach the glitch guard to a hedged-carry verdict. A non-clean record reports its clean return as total_return (the raw compounded
    figure is kept only as total_return_raw_unquarantined) and a CANDIDATE on it is held at COLLECTING. Never upgrades a verdict: the
    registered rule's verdict stands, and `verdict_excluding_glitches` (the same rule on the clean days only) is advisory."""
    g = hedged_carry_glitch_guard(daily)
    out.update(g)
    if g["data_integrity"] == DATA_INTEGRITY_CLEAN:
        return out
    raw = _as_daily_series(daily)
    finite = raw[np.isfinite(raw)]
    adv = _floor(finite[finite.abs() <= HEDGED_CARRY_SUSPECT_ABS_DAILY_RET])
    if hurdle is not None and adv["verdict"] == "CANDIDATE" and adv["ann_return"] < hurdle:
        adv["verdict"] = "FAILED"
    out["verdict_excluding_glitches"] = adv["verdict"]
    out["total_return_raw_unquarantined"] = out["total_return"]
    out["total_return"] = g["clean_return_excluding_glitches"]
    out["ann_return"] = round((1 + g["clean_return_excluding_glitches"]) ** (365 / g["clean_days"]) - 1, 4) if g["clean_days"] else 0.0
    out["integrity_note"] = (f"{len(g['flagged_glitch_days'])} glitch day(s) beyond {HEDGED_CARRY_MAX_ABS_DAILY_RET:.0%}, "
                             f"{len(g['flagged_suspect_days'])} suspect day(s) beyond {HEDGED_CARRY_SUSPECT_ABS_DAILY_RET:.0%}, "
                             f"and {g['missing_days_count']} missing day(s) flagged/quarantined; "
                             "the compounded raw return is not clean carry evidence")
    if out.get("verdict") == "CANDIDATE":
        out["verdict"] = "COLLECTING"
    return out


def verdict_floor(daily: pd.Series) -> dict:
    """12 weeks, positive net return, and no book day worse than -1 %: the point is to see whether the yield and the hedge hold.
    A CANDIDATE also needs apex/forward_bars.py's added bar (audit S07). W53: single-day glitches are quarantined (hedged_carry_glitch_guard)."""
    daily = _as_daily_series(daily)
    return forward_bars.gate(_quarantine(_floor(daily), daily), daily)


def _floor(daily: pd.Series) -> dict:
    daily = _as_daily_series(daily)
    n = int(len(daily) // 7)
    total = float((1 + daily).prod() - 1) if len(daily) else 0.0
    worst = float(daily.min()) if len(daily) else 0.0
    v = "COLLECTING"
    if len(daily) and worst < -0.01:
        v = "FAILED"
    elif n >= 12:
        v = "CANDIDATE" if total > 0 else "FAILED"
    return {"weeks": n, "total_return": round(total, 5), "ann_return": round((1 + total) ** (365 / max(len(daily), 1)) - 1, 4) if len(daily) else 0.0, "worst_day": round(worst, 5), "verdict": v}


def verdict_yield(daily: pd.Series) -> dict:
    """12 weeks, annualised net return of at least the cash-like 4 %, and no book day worse than -1 %.
    W53: single-day glitches are quarantined (hedged_carry_glitch_guard): rotation_calm's +61.31 % is never clean carry evidence."""
    daily = _as_daily_series(daily)
    out = _floor(daily)
    if out["verdict"] == "CANDIDATE" and out["ann_return"] < CASH_HURDLE:
        out["verdict"] = "FAILED"
    return forward_bars.gate(_quarantine(out, daily, hurdle=CASH_HURDLE), daily)


def verdict_carry(daily: pd.Series) -> dict:
    """The macro shadow's bar: 52+ weeks, t >= 2 on weekly returns, mean above zero."""
    if not len(daily):
        return {"weeks": 0, "t": 0.0, "total_return": 0.0, "verdict": "COLLECTING"}
    wk = (1 + daily).resample("W-FRI").prod() - 1
    n, sd = len(wk), wk.std(ddof=1)
    t = float(wk.mean() / sd * math.sqrt(n)) if n > 1 and sd > 0 else 0.0
    v = "COLLECTING"
    if n >= 52:
        v = "CANDIDATE" if t >= 2 and wk.mean() > 0 else ("FAILED" if wk.mean() <= 0 else "COLLECTING")
    return {"weeks": n, "t": round(t, 2), "total_return": round(float((1 + daily).prod() - 1), 5), "verdict": v}


# ------------------------------------------------------------------------------------------------ hl_core
def sleeve_scale(raw: pd.Series, start: pd.Timestamp = START, fallback: float = SLEEVE_SCALE) -> pd.Series:
    """Causal, as in the record, but the record's median until there are 30 live days, as a short or empty history would otherwise read as near-zero volatility."""
    live = raw[raw.index >= start]
    rv = live.rolling(VOL_LOOKBACK, min_periods=MIN_LIVE_DAYS).std().shift(1) * math.sqrt(365)
    return (TARGET_VOL / rv.where(rv > 0)).clip(upper=25.0).fillna(fallback)


def core_score(carry_net: pd.Series, hype_net: pd.Series, start: pd.Timestamp = START, fallback: float = SLEEVE_SCALE) -> pd.Series:
    carry_net, hype_net = carry_net[carry_net.index >= start], hype_net[hype_net.index >= start]
    j = pd.concat({"b": carry_net * sleeve_scale(carry_net, start, fallback), "h": hype_net}, axis=1).dropna()
    return 0.5 * j["b"] + 0.5 * j["h"]


def turbo_score(carry_net: pd.Series, hype_net: pd.Series, sleeve_vol: float, start: pd.Timestamp = START) -> pd.Series:
    """Cluster 54: the Binance sleeve at a higher vol, cut as the whole book falls, using its drawdown through the prior day. The HYPE sleeve is not levered."""
    carry_net, hype_net = carry_net[carry_net.index >= start], hype_net[hype_net.index >= start]
    j = pd.concat({"b": carry_net * sleeve_scale(carry_net, start) * sleeve_vol / TARGET_VOL, "h": hype_net}, axis=1).dropna()
    eq, peak, out = 1.0, 1.0, []
    for b, h in zip(j["b"], j["h"]):
        r = 0.5 * max(0.0, 1 - (1 - eq / peak) / TURBO_DD) * b + 0.5 * h
        eq *= 1 + r
        peak = max(peak, eq)
        out.append(r)
    return pd.Series(out, index=j.index, dtype=float)


def trend_weights(P: pd.DataFrame, V: pd.DataFrame, delist_exit: bool = True) -> pd.DataFrame:
    """The crypto book's trend rule, daily, on the same universe as the carry sleeve. Goes through carry_score, so the newest day is not read as closing everything."""
    elig, _ = universe(V, TOP, 5e5)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    z = sum(((np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    w = (np.sign(z) / dvol).where(elig & z.notna(), 0.0).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    return w.where(delist_mask(P, delist_exit), 0.0)     # as carry_weights (HL_EDGE 95)


def multi_score(carry_net: pd.Series, trend_net: pd.Series, hype_net: pd.Series, active_vol: float, start: pd.Timestamp = MULTI_START) -> pd.Series:
    """Cluster 58: half in the HYPE sleeve, which cannot lever, half in the active book. Above the base level the active half is cut as the whole book falls."""
    j = pd.concat({"carry": carry_net, "trend": trend_net, "h": hype_net}, axis=1).dropna()
    j = j[j.index >= start]
    if not len(j):
        return pd.Series(dtype=float)
    R = pd.DataFrame({"carry": j["carry"] * sleeve_scale(j["carry"], start), "trend": j["trend"] * sleeve_scale(j["trend"], start, TREND_SCALE)})
    active = (risk_parity(R) * R).sum(axis=1)
    j = pd.DataFrame({"a": active * sleeve_scale(active, start, ACTIVE_SCALE) * active_vol / TARGET_VOL, "h": j["h"]})
    eq, peak, out = 1.0, 1.0, []
    for a, x in zip(j["a"], j["h"]):
        cut = max(0.0, 1 - (1 - eq / peak) / TURBO_DD) if active_vol > TARGET_VOL else 1.0
        r = 0.5 * cut * a + 0.5 * x
        eq *= 1 + r
        peak = max(peak, eq)
        out.append(r)
    return pd.Series(out, index=j.index, dtype=float)


MULTI_BOOKS = ("multi_10", "multi_20", "multi_30")


def score_multi(d: Dict[str, pd.DataFrame], carry_net: pd.Series, hype_net: Optional[pd.Series], state: Path) -> dict:
    """The trend sleeve (ts_trend's record, trend_daily.parquet) needs only the carry data. The multi books also need the HYPE sleeve: with
    hype_net None (its spot pair not priced this run) the trend record and its targets are still written and the multi books are not."""
    tw = trend_weights(d["P"], d["V"])
    trend = carry_score(tw, d["P"], d["V"], d["F"], start=MULTI_START)["net"]
    trend = save_daily(state / "trend_daily.parquet", trend.to_frame("net"))["net"]
    if len(tw):                                            # full_stack_max's runner adds trend at TREND_SCALE, as score_stack_max does
        save_targets(state / "trend_targets.json", sleeve_targets(tw.iloc[-1] * TREND_SCALE, str(tw.index[-1].date())))
    out = {}
    if hype_net is None:
        return out
    for label, vol, verdict in (("multi_10", 0.10, verdict_core), ("multi_20", 0.20, verdict_turbo), ("multi_30", 0.30, verdict_turbo)):
        r = multi_score(carry_net, trend, hype_net, vol)
        r = save_daily(state / f"{label}_daily.parquet", r.to_frame("net"))["net"]
        out[label] = verdict(r)
    return out


def record_borrow(state: Path, fetch: Callable, now: pd.Timestamp) -> pd.Series:
    """The USDC borrow rate on each scoring day. The record assumes 5 %, and live interest must be what the venue really charges."""
    got = fetch({"type": "borrowLendReserveState", "token": USDC_TOKEN})
    rate = float(got["borrowYearlyRate"])
    if got.get("supplyYearlyRate") is not None:           # cluster 140: what idle cash could earn. A record only: no book counts it
        _merge(state / "usdc_supply.parquet", pd.DataFrame({"rate": [float(got["supplyYearlyRate"])]}, index=[now.floor("D")]))
    return _merge(state / "usdc_borrow.parquet", pd.DataFrame({"rate": [rate]}, index=[now.floor("D")]))["rate"]


def score_pm(hype: pd.DataFrame, carry_net: pd.Series, borrow: pd.Series, state: Path) -> dict:
    """Cluster 61: hl_core with its HYPE sleeve financed under portfolio margin. Paper only: it has not been seen on a real account."""
    from ..hl_pm import BORROW, pm_hype                    # here because hl_pm reaches into the research modules
    rate = borrow.reindex(hype.index).ffill().fillna(BORROW)
    out = {}
    for label, units in PM_LEVELS:
        r = core_score(carry_net, pm_hype(hype, units, borrow=rate)[0], start=MULTI_START)
        r = save_daily(state / f"{label}_daily.parquet", r.to_frame("net"))["net"]
        out[label] = verdict_core(r)
    return out


def funding_watch(signal: pd.DataFrame, V: pd.DataFrame, hype_hourly: pd.Series, days: int = WATCH_DAYS) -> dict:
    """Carry and the HYPE sleeve both live on funding, and it has been shrinking. What the book's shorts pay over its longs, and HYPE's own rate, against their last half year. Reads only."""
    elig = universe(V, WIDE_TOP, 1e6)[0]
    side = balanced(signal.where(elig))
    f7 = -signal
    spread = (f7.where(side < 0).mean(axis=1) - f7.where(side > 0).mean(axis=1)).dropna() / 7 * 365     # the signal is a 7-day sum
    now, usual = float(spread.tail(days).mean()) if len(spread) else float("nan"), float(spread.tail(WATCH_BASE).median()) if len(spread) else float("nan")
    hype = float(hype_hourly.tail(24 * days).mean() * 24 * 365) if len(hype_hourly) else float("nan")
    return {"carry_spread_30d": round(now, 4), "carry_spread_usual": round(usual, 4), "hype_funding_30d": round(hype, 4),
            "low": bool((usual > 0 and now < WATCH_SHARE * usual) or hype < WATCH_HYPE)}


def score_stagger(d: Dict[str, pd.DataFrame], hype: pd.DataFrame, borrow: pd.Series, state: Path) -> dict:
    """Clusters 98 and 126: pm_core at 1 with the carry sleeve split over all seven weekdays, on 50 and on 100 names, for full_stack_7 and full_stack_w. Paper only, and the order runner still trades the Monday book."""
    from ..hl_pm import BORROW, pm_hype
    sleeve = pm_hype(hype, 1.0, borrow=borrow.reindex(hype.index).ffill().fillna(BORROW))[0]
    out = {}
    for label, top, floor, scale in (("pm_core_7", TOP, 5e5, STAGGER_SCALE), ("pm_core_w", WIDE_TOP, 1e6, WIDE_SCALE)):
        w = carry_weights(d["signal"], d["P"], d["V"], days=tuple(range(7)), top=top, floor=floor)
        raw = carry_score(w, d["P"], d["V"], d["F"], start=MULTI_START)["net"]
        r = core_score(raw, sleeve, start=MULTI_START, fallback=scale)
        r = save_daily(state / f"{label}_daily.parquet", r.to_frame("net"))["net"]
        out[label] = verdict_core(r)
        if label == "pm_core_w":                           # cluster 141: the same book with no coin past COIN_CAP of capital
            scale = sleeve_scale(raw, MULTI_START, scale)
            for name, k in (("pm_core_c2", 2.0), ("pm_core_c", 1.0)):       # cluster 148: twice the volatility, the same limit per coin
                capped = w.mul(k * scale.reindex(w.index).fillna(scale.iloc[0] if len(scale) else WIDE_SCALE), axis=0).clip(-COIN_CAP, COIN_CAP)
                net = carry_score(capped, d["P"], d["V"], d["F"], start=MULTI_START)["net"]
                j = pd.concat({"c": net, "h": sleeve[sleeve.index >= MULTI_START]}, axis=1).dropna()
                c = 0.5 * j["c"] + 0.5 * j["h"]
                c = save_daily(state / f"{name}_daily.parquet", c.to_frame("net"))["net"]
                out[name] = verdict_core(c) if k == 1.0 else verdict_turbo(c)
            save_targets(state / "stack_c_targets.json", capped_targets(w, raw, hype, scale_fallback=WIDE_SCALE))
    return out


def next_scale(raw: pd.Series, fallback: float) -> float:
    """sleeve_scale for the coming day, which the record has not reached yet."""
    next_day = raw.index[-1] + pd.Timedelta(days=1) if len(raw) else MULTI_START
    return float(sleeve_scale(pd.concat([raw, pd.Series([0.0], index=[next_day])]), MULTI_START, fallback).iloc[-1])


def sleeve_targets(w_last: pd.Series, as_of: str) -> dict:
    """One added sleeve's positions for the coming day, as fractions of capital, read by full_stack_max's paper runner."""
    return {"as_of": as_of, "capital": 0, "perps": {c: round(float(x), 5) for c, x in w_last.items() if x and np.isfinite(x)}, "note": "Fractions of capital. Paper only."}


def capped_targets(w: pd.DataFrame, raw: pd.Series, hype: pd.DataFrame, scale_fallback: float = WIDE_SCALE) -> dict:
    """What full_stack_c's runner should hold. Sized for the coming day, capped per coin, and halved because stack_exec doubles the file as it does hl_core's."""
    next_day = raw.index[-1] + pd.Timedelta(days=1) if len(raw) else MULTI_START
    scale = float(sleeve_scale(pd.concat([raw, pd.Series([0.0], index=[next_day])]), MULTI_START, scale_fallback).iloc[-1])
    latest = (w.iloc[-1] * scale).clip(-COIN_CAP, COIN_CAP)
    f = hype.attrs.get("funding")
    on = bool(carry_positions(f, hype.index).iloc[-1]) if f is not None and len(hype.index) else False
    return core_targets(latest, 1.0, on, str(w.index[-1].date()))


def score_unlock(d: Dict[str, pd.DataFrame], state: Path, root: Optional[Path] = None) -> dict:
    """Clusters 150 and 152. The unlock books, 14 and 30 days, on this venue's 100 largest, all seven weekdays, 10 % vol, no coin past the cap. Paper only. Schedules are as published on the day read."""
    from ..data.unlocks import OUT
    from ..hl_size import load_unlocks, unlock_signal             # here because hl_size reaches into the research modules
    P, V = d["P"], d["V"]
    U = load_unlocks(P.index, P.columns, Path(root or OUT))
    out = {}
    for name, days in (("unlock_hl", 14), ("unlock_30_hl", 30)):
        w = carry_weights(unlock_signal(U, P.index, P.columns, days), P, V, days=tuple(range(7)), top=WIDE_TOP, floor=1e6)
        raw = carry_score(w, P, V, d["F"], start=MULTI_START)["net"]
        scale = sleeve_scale(raw, MULTI_START, UNLOCK_SCALE)
        capped = w.mul(scale.reindex(w.index).fillna(scale.iloc[0] if len(scale) else UNLOCK_SCALE), axis=0).clip(-COIN_CAP, COIN_CAP)
        net = carry_score(capped, P, V, d["F"], start=MULTI_START)["net"]
        net = save_daily(state / f"{name}_daily.parquet", net.to_frame("net"))["net"]
        latest = w.iloc[-1]
        out[name] = {**verdict_turbo(net), "longs": int((latest > 0).sum()), "shorts": int((latest < 0).sum())}
    return out


def score_net(d: Dict[str, pd.DataFrame], hype: pd.DataFrame, borrow: pd.Series, state: Path, root: Optional[Path] = None) -> dict:
    """Clusters 158 and 159. Carry and the 30-day unlock book as one set of positions: each coin's two weights added, then the cap on what is held. pm_core_n holds them at equal risk. pm_core_m moves risk from carry as its spread shrinks. Paper only."""
    from ..data.unlocks import OUT
    from ..hl_edge import balanced
    from ..hl_onchain import mix_share
    from ..hl_pm import BORROW, pm_hype
    from ..hl_size import load_unlocks, unlock_signal
    P, V = d["P"], d["V"]
    seven = tuple(range(7))
    wc = carry_weights(d["signal"], P, V, days=seven, top=WIDE_TOP, floor=1e6)
    wu = carry_weights(unlock_signal(load_unlocks(P.index, P.columns, Path(root or OUT)), P.index, P.columns, 30), P, V, days=seven, top=WIDE_TOP, floor=1e6)
    rc, ru = carry_score(wc, P, V, d["F"], start=MULTI_START)["net"], carry_score(wu, P, V, d["F"], start=MULTI_START)["net"]
    sc, su = sleeve_scale(rc, MULTI_START, WIDE_SCALE), sleeve_scale(ru, MULTI_START, UNLOCK_SCALE)
    side = balanced(d["signal"].where(universe(V, WIDE_TOP, 1e6)[0]))
    f7 = -d["signal"]
    share = mix_share(f7.where(side < 0).mean(axis=1) - f7.where(side > 0).mean(axis=1))
    sleeve = pm_hype(hype, 1.0, borrow=borrow.reindex(hype.index).ffill().fillna(BORROW))[0]
    out = {}

    def row(x: pd.Series, fallback: float) -> pd.Series:
        return x.reindex(P.index).fillna(x.iloc[0] if len(x) else fallback)

    for name, kc, ku in (("pm_core_n", 1.0, 1.0), ("pm_core_m", share.reindex(P.index).fillna(1.0), 2.0 - share.reindex(P.index).fillna(1.0))):
        net_w = wc.mul(row(sc, WIDE_SCALE) * kc, axis=0).clip(-COIN_CAP, COIN_CAP).add(wu.mul(row(su, UNLOCK_SCALE) * ku, axis=0).clip(-COIN_CAP, COIN_CAP), fill_value=0.0).clip(-COIN_CAP, COIN_CAP)
        net = carry_score(net_w, P, V, d["F"], start=MULTI_START)["net"]
        j = pd.concat({"c": net, "h": sleeve[sleeve.index >= MULTI_START]}, axis=1).dropna()
        c = 0.5 * j["c"] + 0.5 * j["h"]
        c = save_daily(state / f"{name}_daily.parquet", c.to_frame("net"))["net"]
        out[name] = verdict_turbo(c)
        if name == "pm_core_n":
            f = hype.attrs.get("funding")
            on = bool(carry_positions(f, hype.index).iloc[-1]) if f is not None and len(hype.index) else False
            save_targets(state / "stack_n_targets.json", core_targets(net_w.iloc[-1], 1.0, on, str(P.index[-1].date())))
            out["net_coins"] = int((net_w.iloc[-1] != 0).sum())
    return out


def score_net_more(d: Dict[str, pd.DataFrame], hype: pd.DataFrame, borrow: pd.Series, state: Path, root: Optional[Path] = None) -> dict:
    """Clusters 167 to 169. The netted book with other unlock signals. pm_core_b is the blend fixed before its holdout was opened. pm_core_90 was added after seeing the results, which forward dates can still judge fairly. Clusters 190 and 193: pm_core_band and pm_core_slow are pm_core_b trading less. Paper only."""
    from ..data.unlocks import OUT
    from ..hl_pm import BORROW, pm_hype
    from ..hl_size import load_unlocks, unlock_signal
    from ..hl_supply import blend_signal
    from ..hl_turnover import BAND_NARROW, band_path, sticky_scale
    P, V = d["P"], d["V"]
    seven = tuple(range(7))
    U = load_unlocks(P.index, P.columns, Path(root or OUT))
    signals = {"pm_core_b": blend_signal(U, universe(V, WIDE_TOP, 1e6)[0], P.index, P.columns), "pm_core_90": unlock_signal(U, P.index, P.columns, 90)}
    wc = carry_weights(d["signal"], P, V, days=seven, top=WIDE_TOP, floor=1e6)
    sc = sleeve_scale(carry_score(wc, P, V, d["F"], start=MULTI_START)["net"], MULTI_START, WIDE_SCALE)
    sleeve = pm_hype(hype, 1.0, borrow=borrow.reindex(hype.index).ffill().fillna(BORROW))[0]
    out = {}

    def row(x: pd.Series, fallback: float) -> pd.Series:
        return x.reindex(P.index).fillna(x.iloc[0] if len(x) else fallback)

    def netted(a: pd.Series, b: pd.Series, wu: pd.DataFrame) -> pd.DataFrame:
        return wc.mul(row(a, WIDE_SCALE), axis=0).clip(-COIN_CAP, COIN_CAP).add(wu.mul(row(b, UNLOCK_SCALE), axis=0).clip(-COIN_CAP, COIN_CAP), fill_value=0.0).clip(-COIN_CAP, COIN_CAP)

    def write(name: str, held: pd.DataFrame) -> None:
        net = carry_score(held, P, V, d["F"], start=MULTI_START)["net"]
        j = pd.concat({"c": net, "h": sleeve[sleeve.index >= MULTI_START]}, axis=1).dropna()
        c = 0.5 * j["c"] + 0.5 * j["h"]
        c = save_daily(state / f"{name}_daily.parquet", c.to_frame("net"))["net"]
        out[name] = verdict_turbo(c)

    for name, sig in signals.items():
        wu = carry_weights(sig, P, V, days=seven, top=WIDE_TOP, floor=1e6)
        su = sleeve_scale(carry_score(wu, P, V, d["F"], start=MULTI_START)["net"], MULTI_START, UNLOCK_SCALE)
        both = netted(sc, su, wu)
        write(name, both)
        if name == "pm_core_b":
            write("pm_core_band", band_path(both, BAND_NARROW))
            write("pm_core_slow", netted(sticky_scale(sc), sticky_scale(su), wu))
            # What full_stack_b holds, for the forward ledger, as score_net writes it for full_stack_n. Nothing trades it
            f = hype.attrs.get("funding")
            on = bool(carry_positions(f, hype.index).iloc[-1]) if f is not None and len(hype.index) else False
            save_targets(state / "stack_b_targets.json", core_targets(both.iloc[-1], 1.0, on, str(P.index[-1].date())))
    return out


def score_ml(d: Dict[str, pd.DataFrame], state: Path, train: Optional[Callable] = None) -> dict:
    """Cluster 78, scored from MULTI_START with a model frozen on data that ends before it. Paper only. Trained on Binance's record and applied to this venue's data, where it has never run."""
    from ..hl_quant import frozen_model, live_signal, neutral_weights      # here because hl_quant reaches into the research modules
    model = frozen_model(state / "xs_ml_net.joblib", train)
    w = neutral_weights(live_signal(model, d["P"], d["V"], d["F"].fillna(0.0)), d["P"], d["V"], live=True)
    raw = carry_score(w, d["P"], d["V"], d["F"], start=MULTI_START)["net"]
    r = raw * sleeve_scale(raw, MULTI_START, ML_SCALE) if len(raw) else raw
    r = save_daily(state / "xs_ml_net_daily.parquet", r.to_frame("net"))["net"]
    latest = w.iloc[-1]
    save_targets(state / "ml_targets.json", sleeve_targets(latest * next_scale(raw, ML_SCALE), str(w.index[-1].date())))   # for full_stack_max's runner
    return {"xs_ml_net": {**verdict_turbo(r), "longs": int((latest > 0).sum()), "shorts": int((latest < 0).sum())}}


def verdict_core(daily: pd.Series) -> dict:
    if not len(daily):
        return {"weeks": 0, "total_return": 0.0, "ann_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "verdict": "COLLECTING"}
    eq = (1 + daily).cumprod()
    dd, worst, total = float((1 - eq / eq.cummax().clip(lower=1.0)).max()), float(daily.min()), float(eq.iloc[-1] - 1)
    weeks = int(len(daily) // 7)
    ann = (1 + total) ** (365 / len(daily)) - 1
    v = "COLLECTING"
    if worst < CORE_WORST_DAY or dd >= CORE_MAX_DD:
        v = "FAILED"
    elif weeks >= 12:
        v = "CANDIDATE" if ann >= CASH_HURDLE else "FAILED"
    return forward_bars.gate({"weeks": weeks, "total_return": round(total, 5), "ann_return": round(ann, 4), "max_dd": round(dd, 5), "worst_day": round(worst, 5),
                              "verdict": v}, daily)


def verdict_turbo(daily: pd.Series) -> dict:
    """Paper only. Fails at a 25 % drawdown or a miss on the 4 % return at 12 weeks; a single day has no limit of its own, as the levered sleeve can pass -3 %."""
    if not len(daily):
        return {"weeks": 0, "total_return": 0.0, "ann_return": 0.0, "max_dd": 0.0, "worst_day": 0.0, "verdict": "COLLECTING"}
    eq = (1 + daily).cumprod()
    dd, total = float((1 - eq / eq.cummax().clip(lower=1.0)).max()), float(eq.iloc[-1] - 1)
    weeks, ann = int(len(daily) // 7), (1 + total) ** (365 / len(daily)) - 1
    v = "FAILED" if dd >= TURBO_MAX_DD else ("COLLECTING" if weeks < 12 else ("CANDIDATE" if ann >= CASH_HURDLE else "FAILED"))
    return forward_bars.gate({"weeks": weeks, "total_return": round(total, 5), "ann_return": round(ann, 4), "max_dd": round(dd, 5),
                              "worst_day": round(float(daily.min()), 5), "verdict": v}, daily)


def core_targets(w_last: pd.Series, scale: float, hype_on: bool, as_of: str) -> dict:
    """What the book would hold, as a fraction of total capital. A paper record only: nothing reads this to trade."""
    perps = {c: round(float(x) * scale * 0.5, 5) for c, x in w_last.items() if x != 0}
    hedge = 0.5 / CORE_CAPITAL if hype_on else 0.0
    gross = sum(abs(x) for x in perps.values())
    return {"as_of": as_of, "capital": 0, "binance_sleeve_perps": dict(sorted(perps.items(), key=lambda kv: -kv[1])), "binance_sleeve_gross": round(gross, 4),
            "hype_sleeve": {"spot_HYPE": round(hedge, 5), "perp_HYPE": round(-hedge, 5)}, "note": "Fractions of capital. Paper only, no orders."}


_ORIG_PATH_REPLACE = Path.replace


def save_targets(path: Path, targets: dict) -> None:
    """Whole or not at all: the runner reads this file, and a crash or a killed score must not leave half of it behind.
    Uses fsutil.replace_retry on Windows so transient reader locks (e.g. Control Center) never abort the write."""
    from ..fsutil import replace_retry
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(targets, indent=1))
        f.flush()
        os.fsync(f.fileno())
    if Path.replace is _ORIG_PATH_REPLACE:
        replace_retry(tmp, path)
    else:
        tmp.replace(path)


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    if close_timing.on():                                  # audit Y06, owner's switch: the first tick after the UTC close, then each tick until one finishes
        return close_timing.rebuild_due(pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"]), now)
    return (now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"])) >= pd.Timedelta(hours=RUN_EVERY_H)


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, fetch: Optional[Callable] = None,
        get: Callable = keepalive.get, *, canonical_only: bool = False) -> dict:
    """get: requests.get on a kept-alive connection (http_keepalive) for Binance's premium files; fetch: hl_data.post, which is too."""
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    fetch = fetch or (lambda body: post(body, pause=1.5))
    state.mkdir(parents=True, exist_ok=True)
    with close_timing.building(state, now):                # switch on only: the loops wait for this build instead of trading the old file
        out = _run(state, now, fetch, get)
    if canonical_only:
        from ..hl_pm import ARCHIVED_NOISY_PM_VARIANTS
        archives = ARCHIVED_NOISY_PM_VARIANTS | ARCHIVED_NOISY_FULL_STACK_VARIANTS
        return {name: row for name, row in out.items() if name not in archives}
    return out


def restate_rotation_calm(now: Optional[pd.Timestamp] = None, fetch: Optional[Callable] = None) -> Path:
    """Owner-run retrospective comparison with today's canonical universe, written to a separate record."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    fetch = fetch or (lambda body: post(body, pause=1.5))
    dest = STATE / ROTATION_RESTATEMENT
    with tempfile.TemporaryDirectory() as scratch:
        pairs = refresh_pairs(int(now.timestamp() * 1000), fetch, Path(scratch), require_canonical_spot=True)
        if not pairs or "XMR" in pairs:
            raise ValueError("Expected a populated canonical universe without the historical XMR1 pair")
        net = rotation_book(pairs, margin=True, max_rise=MAX_RISE, live=True)[0]
        net = net[net.index >= START]
        if pd.Timestamp("2026-11-20") not in net.index or not np.isfinite(net).all():
            raise ValueError("Canonical restatement is missing the anomaly day or has invalid returns")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".parquet", delete=False) as handle:
            tmp = Path(handle.name)
        try:
            net.to_frame("net").assign(classification="SEEN_DATES_NOT_EVIDENCE").to_parquet(tmp)
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    return dest


def _run(state: Path, now: pd.Timestamp, fetch: Callable, get: Callable) -> dict:
    out: dict = {"ran": now.isoformat(timespec="seconds"), "start": str(START.date()), "capital": 0}
    refused: Dict[str, str] = {}
    data = refresh_pairs(int(now.timestamp() * 1000), fetch, require_canonical_spot=True, rejected=refused)   # W53: canonical spot, always
    out["spot_pairs_refused"] = dict(sorted(refused.items()))
    # W62 A18: a refused spot pair is not priced, so the books built on it are not scored this run, and they say why in not_scored. It no
    # longer stops the run: from 2026-12-02 every pair was refused (the venue marks none of UBTC/UETH/USOL/HYPE/UZEC isCanonical), the
    # KeyError on BTC killed every run, and the books that read no spot pair (binance_carry, trend, unlock, xs_ml_net) stopped with them.
    not_scored: Dict[str, str] = {}
    raw: Dict[str, pd.Series] = {}
    plans = (("floor_carry", tuple(sorted(CORE)), lambda: fixed_with_margin(data, sorted(CORE))[0], verdict_floor),
             ("hype_carry", ("HYPE",), lambda: fixed_with_margin(data, ["HYPE"])[0], verdict_yield),
             ("rotation_calm", (), lambda: rotation_book(data, margin=True, max_rise=MAX_RISE, live=True)[0], verdict_yield))
    for name, coins, build, verdict in plans:
        why = pairs_not_priced(data, coins)
        if why:
            not_scored[name] = why
            continue
        raw[name] = build()
        r = raw[name][raw[name].index >= forward_start(state, name)]
        r = save_daily(state / f"{name}_daily.parquet", r.to_frame("net"))["net"]
        out[name] = verdict(r)
    hype_net = raw.get("hype_carry")
    hype_why = not_scored.get("hype_carry")
    d = refresh_carry(now, fetch, get)
    out["carry_provenance"] = d.get("carry_provenance", {})
    w = carry_weights(d["signal"], d["P"], d["V"])
    sc = carry_score(w, d["P"], d["V"], d["F"])
    sc = save_daily(state / "carry_daily.parquet", sc)
    latest = w.iloc[-1]
    out["binance_carry"] = {**verdict_carry(sc["net"]), "as_of": str(w.index[-1].date()), "longs": int((latest > 0).sum()), "shorts": int((latest < 0).sum()),
                            "signal_coins": int(d["signal"].iloc[-1].notna().sum())}
    if hype_net is not None:
        core = core_score(sc["net"], hype_net)
        core = save_daily(state / "hl_core_daily.parquet", core.to_frame("net"))["net"]
        out["hl_core"] = verdict_core(core)
        for label, vol in (("core_turbo_20", 0.20), ("core_turbo_30", 0.30)):
            t = turbo_score(sc["net"], hype_net, vol)
            t = save_daily(state / f"{label}_daily.parquet", t.to_frame("net"))["net"]
            out[label] = verdict_turbo(t)
        live_net = sc["net"]
        next_day = live_net.index[-1] + pd.Timedelta(days=1) if len(live_net) else START
        scale = float(sleeve_scale(pd.concat([live_net, pd.Series([0.0], index=[next_day])])).iloc[-1])    # the scale for the coming day
        h = data["HYPE"]
        targets = core_targets(latest, scale, bool(carry_positions(h.attrs["funding"], h.index).iloc[-1]), str(w.index[-1].date()))
        save_targets(state / "hl_core_targets.json", targets)
        out["hl_core"]["longs"] = sum(x > 0 for x in targets["binance_sleeve_perps"].values())
        out["hl_core"]["shorts"] = sum(x < 0 for x in targets["binance_sleeve_perps"].values())
    else:                                                  # hl_core_targets.json keeps its old as_of: the order runners hold on stale targets
        for name in ("hl_core", "core_turbo_20", "core_turbo_30", "hl_core_targets"):
            not_scored[name] = hype_why or "the HYPE sleeve was not scored"
    try:
        out.update(score_multi(d, sc["net"], hype_net, state))
        if hype_net is None:
            not_scored.update({name: hype_why or "the HYPE sleeve was not scored" for name in MULTI_BOOKS})
    except Exception as e:                                 # a paper-only addition must not stop hl_core's record or targets. The status view reports it
        out["multi_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    borrow = None
    try:
        borrow = record_borrow(state, fetch, now)
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["pm_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    hype_pair_why = pairs_not_priced(data, ("HYPE",))
    if hype_pair_why:                                      # every HYPE-hedged book below reads the HYPE spot/perp frame
        for step in ("score_pm", "score_stagger", "score_net_more", "score_net", "funding_watch"):
            not_scored[step] = hype_pair_why
    try:
        if borrow is not None and not hype_pair_why:
            out.update(score_pm(data["HYPE"], sc["net"], borrow, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["pm_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        if borrow is not None and not hype_pair_why:
            out.update(score_stagger(d, data["HYPE"], borrow, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["stagger_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        if borrow is not None and not hype_pair_why:
            out.update(score_net_more(d, data["HYPE"], borrow, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["net_more_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        if borrow is not None and not hype_pair_why:
            out.update(score_net(d, data["HYPE"], borrow, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["net_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        out.update(score_unlock(d, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["unlock_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        out.update(score_ml(d, state))
    except Exception as e:                                 # the same: it must not stop hl_core's record or targets
        out["ml_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    try:
        if not hype_pair_why:
            out["funding_watch"] = funding_watch(d["signal"], d["V"], data["HYPE"].attrs["funding"])
    except Exception as e:                                 # a watch must not stop the record
        out["watch_error"] = f"{type(e).__name__}: {str(e)[:200]}"
    out["not_scored"] = dict(sorted(not_scored.items()))   # always present: {} when every book was scored
    tmp = state / "summary.tmp"
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(state / "summary.json")
    return out


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--canonical-only", action="store_true", help="Show canonical family rows in the report.")
    mode.add_argument("--restate-rotation-calm", action="store_true",
                      help="Owner action. Write a separate canonical seen-dates restatement.")
    args = parser.parse_args()
    if args.restate_rotation_calm:
        print(restate_rotation_calm())
    else:
        print(json.dumps(run(canonical_only=args.canonical_only), indent=1))
