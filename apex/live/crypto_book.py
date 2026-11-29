"""Paper (later live) runner for the crypto-perp book: xs_carry + xs_mom + ts_trend on Hyperliquid.

The sizing is the backtest's, recomputed every hour from public Hyperliquid data:
  1. hourly candles + hourly funding for the 30 coins (incremental parquet cache)
  2. each sleeve's weights from apex.edges (same functions as the sweep) and its simulated daily returns
  3. causal inverse-vol (90 d) across sleeves, then scale the book to `target_vol` on 90 d realised vol
  4. coin notional = weight x equity x control size scale, capped at `max_gross` x equity
The paper account marks to Hyperliquid mids, pays/receives hourly funding on what it holds and pays
taker + slippage on every rebalance. A rebalance is skipped when the change is under `band` of equity.

Operator control (apex.live.control): pause = no trades; disable_symbol = that coin to zero;
disable_strategy = that sleeve out of the book; size_multiplier and the circuit level scale the whole book;
flatten_all / kill = go flat (kill also stops the loop). Live order routing is not wired: paper only.
APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE=binance opts into the Binance settlement cache. Set
APEX_CRYPTO_BOOK_BINANCE_FUNDING_DIR to override the collector's default cache directory.
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

from ..data.funding import _get
from ..edges import COINS, EDGES, _norm, fresh_coins, hourly_vol, run_edge
from ..fsutil import write_parquet
from .control import Control
from .runner import Journal

SLEEVES = ("xs_carry", "xs_mom", "ts_trend")
MAX_MID_JUMP = 0.20          # a mid more than 20 % away from the last closed bar's close is treated as bad data
MAX_BAR_AGE_H = 3.0          # newest closed bar older than this -> data stale, no trades this cycle
MIN_COVERAGE = 0.8           # fewer than 80 % of coins priced -> no trades this cycle
BACKUPS_KEPT = 30
BINANCE_FUNDING_DIR = "data/live_multi_venue/binance/funding"
BINANCE_MAX_FUNDING_AGE = pd.Timedelta(hours=8, minutes=1)  # 8h settlement cadence plus timestamp jitter
BINANCE_MAX_ABS_FUNDING_RATE = Decimal("0.20")  # per 8h settlement plausibility bound


def sanitize_mids(mids: Dict[str, float], last_close: pd.Series) -> Tuple[Dict[str, float], Dict[str, str]]:
    """Drop mids that are non-finite, non-positive, or jump > MAX_MID_JUMP from the last closed bar."""
    ok, bad = {}, {}
    for c, v in mids.items():
        ref = last_close.get(c) if last_close is not None else None
        if v is None or not np.isfinite(v) or v <= 0:
            bad[c] = "non-positive"
        elif ref is not None and np.isfinite(ref) and ref > 0 and abs(v / ref - 1) > MAX_MID_JUMP:
            bad[c] = f"jump {v / ref - 1:+.1%} vs last bar"
        else:
            ok[c] = v
    return ok, bad
HL_TAKER_BP, SLIP_BP = 4.5, 2.0
HL_INFO = "https://api.hyperliquid.xyz/info"


def _post(body: dict):
    from .. import ratelimit as rl
    rl.acquire(rl.info_weight(body), "research")
    ans = json.loads(_get(HL_INFO, json.dumps(body).encode()))
    if isinstance(ans, list):
        extra = rl.items_weight(body, len(ans))
        if extra:
            rl.charge(extra)
    return ans


class HyperliquidFeed:
    """Hourly candles and funding, cached per coin and topped up from the last stored row."""

    def __init__(self, coins=COINS, cache_dir: str = "data/live_hl", hours: int = 4800, pause: float = 0.3):
        self.coins, self.dir, self.hours, self.pause = list(coins), Path(cache_dir), hours, pause
        self.skipped: list = []                              # coins the last panel left out as stale, with why
        self.notes: list = []                                # cache files moved aside, coins whose read failed this panel (F-3)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _since(self, path: Path, now_ms: int) -> Tuple[Optional[pd.DataFrame], int]:
        from ..fsutil import read_parquet_or_aside
        old = read_parquet_or_aside(path, self.notes)         # lane F, F-3: a torn cache file is moved aside and fetched again
        start = now_ms - self.hours * 3_600_000
        if old is not None and len(old):
            start = max(start, int(old.index[-1].timestamp() * 1000) + 1)
        return old, start

    def candles(self, coin: str, now_ms: int) -> pd.DataFrame:
        path = self.dir / f"{coin}_1h.parquet"
        old, start = self._since(path, now_ms)
        rows = _post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": now_ms}})
        time.sleep(self.pause)
        new = pd.DataFrame({"close": [float(r["c"]) for r in rows], "volume": [float(r["v"]) for r in rows]},
                           index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
        df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if rows or old is not None else new
        df = df[~df.index.duplicated(keep="last")].sort_index()
        closed = df.index + pd.Timedelta(hours=1) <= pd.Timestamp(now_ms, unit="ms")
        write_parquet(df[closed], path)                      # whole or not at all (F-3). The bar still forming is returned but never stored: a reader of the cache after a
        return df                                            # missed hour would take its price so far as its close (HL_EDGE section 45)

    def funding(self, coin: str, now_ms: int) -> pd.Series:
        path = self.dir / f"{coin}_funding.parquet"
        old, t = self._since(path, now_ms)
        rows = []
        while t < now_ms:
            batch = _post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
            time.sleep(self.pause)
            if not batch:
                break
            rows += batch
            nt = batch[-1]["time"] + 1
            if nt <= t or len(batch) < 500:
                break
            t = nt
        new = pd.DataFrame({"rate": [float(r["fundingRate"]) for r in rows]},
                           index=pd.to_datetime([r["time"] for r in rows], unit="ms"))
        df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if rows or old is not None else new
        df = df[~df.index.duplicated(keep="last")].sort_index()
        write_parquet(df, path)
        return df["rate"]

    def mids(self) -> Dict[str, float]:
        m = _post({"type": "allMids"})
        return {c: float(m[c]) for c in self.coins if c in m}

    def panel(self, now: Optional[pd.Timestamp] = None):
        """Closed hourly bars only (a bar labelled t closes at t+1h). Funding is charged on the bar that ends
        at the settlement, as in apex.edges."""
        now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
        now_ms = int(now.timestamp() * 1000)
        close, vol, fund, bars = {}, {}, {}, {}
        failed = []
        self.read_failed: set = set()                        # coins not read this hour: held as they are, never closed for it (cycle)
        for c in self.coins:
            try:                                             # one coin's failed read or fetch leaves that coin out this hour (lane F, low)
                d = self.candles(c, now_ms)
            except Exception as e:
                failed.append(f"{c}: {type(e).__name__}")
                self.read_failed.add(c)
                continue
            bars[c] = d[d.index + pd.Timedelta(hours=1) <= now]
        live, self.skipped = fresh_coins({c: (d.index[-1] if len(d) else None) for c, d in bars.items()})
        self.skipped = list(self.skipped) + [f"{x}, not read this hour" for x in failed]
        for c in list(live):                                 # a delisted coin (TON) is left out rather than held at its last price
            try:
                f = self.funding(c, now_ms)
            except Exception as e:
                self.skipped.append(f"{c}: funding {type(e).__name__}, not read this hour")
                self.read_failed.add(c)
                continue
            d = bars[c]
            close[c], vol[c] = d["close"], d["volume"] * d["close"]
            fund[c] = f.groupby((f.index - pd.Timedelta(hours=1)).floor("h")).sum()
        P = pd.concat(close, axis=1).sort_index()
        V = pd.concat(vol, axis=1).reindex(P.index)
        F = pd.concat(fund, axis=1).reindex(P.index).reindex(columns=P.columns)
        return P, V, F


def _normalize_carry_rank_source(source) -> str:
    return source.strip().lower() if isinstance(source, str) else ""


def _funding_rate(value) -> Decimal:
    try:
        return Decimal(str(value))
    except DecimalException:
        return Decimal("NaN")


def _binance_carry(P, hvol, funding: Mapping[str, pd.Series] | None, as_of) -> Tuple[pd.DataFrame, bool]:
    """Weekly carry rank from seven days of settled Binance funding. Size with the book's existing risk model."""
    flat = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    if not len(P) or not isinstance(funding, Mapping) or not funding or len(P.columns) < 6:
        return flat, False
    utc = pd.to_datetime(P.index, utc=True)
    monday = np.flatnonzero((utc.dayofweek == 0) & (utc.hour == 0))
    if not len(monday):
        return flat, False
    sides = flat.iloc[monday].copy()
    signals = {i: {} for i in monday}
    closes = utc + pd.Timedelta(hours=1)
    checks = closes if as_of is None else closes.append(pd.DatetimeIndex([pd.to_datetime(as_of, utc=True)]))
    available = np.ones(len(checks), dtype=bool)
    for coin in P.columns:
        history = funding.get(coin)
        if (not isinstance(history, pd.Series) or history.empty
                or not isinstance(history.index, pd.DatetimeIndex) or history.index.hasnans):
            return flat, False
        history = history.sort_index()
        stamps = pd.to_datetime(history.index, utc=True)
        rates = [_funding_rate(value) for value in history]
        starts = stamps.searchsorted(checks - pd.Timedelta(days=7), side="right")
        ends = stamps.searchsorted(checks, side="right")
        invalid = stamps.duplicated(keep=False) | np.array([
            (not rate.is_finite()) or rate.copy_abs() > BINANCE_MAX_ABS_FUNDING_RATE
            for rate in rates
        ])
        bad = np.r_[0, invalid.cumsum()]  # Prefix counts make each trailing window check constant-time.
        gaps = np.r_[False, (stamps[1:] - stamps[:-1]) > BINANCE_MAX_FUNDING_AGE]
        missing = np.r_[0, gaps.cumsum()]
        fresh = ((ends > starts) & (checks - stamps.take(np.maximum(ends - 1, 0)) <= BINANCE_MAX_FUNDING_AGE)
                 & (bad[ends] == bad[starts]) & (missing[ends] == missing[np.minimum(starts + 1, ends)]))
        available &= fresh
        days = stamps.round("h").normalize()
        for i in monday:
            lo, hi = starts[i], ends[i]
            vol = hvol[coin].iat[i]
            if fresh[i] and days[lo:hi].nunique() >= 5 and np.isfinite(vol) and vol > 0 and pd.notna(P[coin].iat[i]):
                try:
                    with localcontext(Context(prec=50)) as ctx:
                        ctx.traps[Inexact] = True
                        signals[i][coin] = sum(rates[lo:hi], Decimal(0))
                except DecimalException:
                    available[i] = False

    rebalance_ok = False
    for i, score in signals.items():
        if available[i] and len(score) >= 6:
            groups: Dict[Decimal, list[str]] = {}
            for coin, total in score.items():
                groups.setdefault(total, []).append(coin)
            m = len(score)
            gt = 0
            for total in sorted(groups, reverse=True):
                coins = groups[total]
                twice_rank = 2 * gt + len(coins) + 1
                if 3 * twice_rank <= 2 * m:
                    sides.loc[P.index[i], coins] = -1.0
                elif 3 * twice_rank > 4 * m:
                    sides.loc[P.index[i], coins] = 1.0
                gt += len(coins)
            if i == monday[-1]:
                rebalance_ok = True
    available[len(P) - 1] &= available[-1]
    usable = pd.Series(available[:len(P)], index=P.index)
    risk_at_rebalance = hvol.iloc[monday]
    weekly = _norm(sides.div(risk_at_rebalance), risk_at_rebalance).fillna(0.0)
    ready = bool(rebalance_ok and available[len(P) - 1])
    return weekly.reindex(P.index).ffill().fillna(0.0).where(usable, 0.0, axis=0), ready


def target_weights(P, V, F, target_vol: float = 0.10, max_gross: float = 3.0, sleeves=SLEEVES,
                   cost_bp: float = HL_TAKER_BP + SLIP_BP, *, carry_rank_source: str = "hl",
                   binance_funding: Mapping[str, pd.Series] | None = None, as_of=None) -> Tuple[pd.Series, dict]:
    """Coin weights for the next hour. Binance input maps coins to rates indexed by UTC settlement time."""
    h = hourly_vol(P)
    W, R = {}, {}
    source = _normalize_carry_rank_source(carry_rank_source)
    carry_status = "disabled" if "xs_carry" not in sleeves else "ready"
    for name in sleeves:
        if name == "xs_carry" and source != "hl":
            if source == "binance":
                carry, ready = _binance_carry(P, h, binance_funding, as_of)
            else:
                carry, ready = None, False
            if carry is None or not ready:
                carry_status = "unavailable"
                continue
            w = carry
        else:
            w = EDGES[name](P, V, F, h)
        W[name] = w.reindex_like(P).fillna(0.0).where(P.notna(), 0.0).iloc[-1]
        # Binance supplies the rank only. Hyperliquid's funding still settles simulated holdings.
        d = run_edge(name, P, V, F, h, fn=lambda *_: w, cost_bp=cost_bp)["daily"]
        R[name] = d.iloc[:-1]                                # drop the unfinished UTC day
    R = pd.DataFrame(R)
    sv = R.rolling(90, min_periods=30).std().iloc[-1] if len(R) else pd.Series(dtype=float)
    inv = (1.0 / sv.replace(0, np.nan)).dropna()
    sw = pd.Series(dtype=float)
    if len(inv):
        sw = inv / inv.sum()
    elif W:
        sw = pd.Series(1.0 / len(W), index=list(W))
    book = (R[sw.index] * sw).sum(axis=1)
    rv = book.rolling(90, min_periods=30).std().iloc[-1] * math.sqrt(365) if len(book) else float("nan")
    lev = float(min(target_vol / rv, 25.0)) if rv and np.isfinite(rv) and rv > 0 else 1.0
    w = sum((sw[k] * W[k] for k in sw.index), start=pd.Series(0.0, index=P.columns)) * lev
    gross = float(w.abs().sum())
    if gross > max_gross:
        w *= max_gross / gross
    diag = {"sleeve_w": sw.round(4).to_dict(), "book_vol_unlevered": None if not np.isfinite(rv) else round(rv, 5),
            "lev": round(lev, 3), "gross": round(float(w.abs().sum()), 3), "net": round(float(w.sum()), 3),
            "last_bar": str(P.index[-1]), "sleeve_days": int(len(R)),
            "carry_rank_source": source, "carry_rank_status": carry_status}
    return w.fillna(0.0), diag


@dataclass
class PaperState:
    equity: float = 100_000.0
    qty: Dict[str, float] = field(default_factory=dict)
    px: Dict[str, float] = field(default_factory=dict)
    funding_through: Optional[str] = None              # last funding timestamp already charged
    peak: float = 0.0
    day: str = ""
    day_start: float = 0.0
    fees: float = 0.0
    funding_paid: float = 0.0
    last_bar: Optional[str] = None


class PaperBook:
    def __init__(self, state_dir: str = "state/crypto_book", equity: float = 100_000.0, cost_bp: float = HL_TAKER_BP + SLIP_BP,
                 band: float = 0.002):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "paper.json"
        self.state = PaperState(**json.loads(self.path.read_text(encoding="utf-8"))) if self.path.exists() else PaperState(equity=equity)
        self.cost_bp, self.band = cost_bp, band

    def save(self):
        e = self.state.equity
        if not np.isfinite(e) or e <= 0:
            raise RuntimeError(f"refusing to save corrupt paper state (equity={e})")
        bdir = self.dir / "backups"
        bdir.mkdir(exist_ok=True)
        today = bdir / f"paper_{datetime.now(timezone.utc):%Y-%m-%d}.json"
        if self.path.exists() and not today.exists():
            today.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")
            for old in sorted(bdir.glob("paper_*.json"))[:-BACKUPS_KEPT]:
                old.unlink()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def mark(self, mids: Dict[str, float]) -> float:
        s = self.state
        for c, q in s.qty.items():
            if c in mids and c in s.px:
                s.equity += q * (mids[c] - s.px[c])
        s.px.update({c: v for c, v in mids.items()})
        return s.equity

    def charge_funding(self, F_raw: Dict[str, pd.Series]) -> float:
        """Funding settled after `funding_through` on current holdings (long pays a positive rate)."""
        s = self.state
        since = pd.Timestamp(s.funding_through) if s.funding_through else None
        paid, latest = 0.0, since
        for c, f in F_raw.items():
            f = f[f.index > since] if since is not None else f.iloc[-1:0]   # nothing back-charged on first run
            if len(f) and s.qty.get(c):
                paid += s.qty[c] * s.px.get(c, 0.0) * float(f.sum())
            if len(f):
                latest = max(latest, f.index[-1]) if latest is not None else f.index[-1]
        if latest is None:
            latest = max((f.index[-1] for f in F_raw.values() if len(f)), default=None)
        s.funding_through = None if latest is None else str(latest)
        s.equity -= paid
        s.funding_paid += paid
        return paid

    def rebalance(self, w: pd.Series, scale: float, mids: Dict[str, float], hold=()) -> Dict[str, float]:
        """hold: coins left exactly as held this cycle (not read this hour: a missing bar is not a signal to close)."""
        s, trades = self.state, {}
        for c in sorted(set(w.index) | set(s.qty)):
            px = mids.get(c)
            if not px or c in hold:
                continue
            tgt = float(w.get(c, 0.0)) * scale * s.equity / px
            dq = tgt - s.qty.get(c, 0.0)
            if abs(dq * px) < self.band * s.equity and not (tgt == 0.0 and s.qty.get(c)):
                continue
            fee = abs(dq * px) * self.cost_bp * 1e-4
            s.equity -= fee
            s.fees += fee
            s.qty[c] = tgt
            trades[c] = round(dq * px, 2)
        s.qty = {c: q for c, q in s.qty.items() if q}
        return trades

    def gross(self) -> float:
        s = self.state
        return sum(abs(q) * s.px.get(c, 0.0) for c, q in s.qty.items()) / s.equity if s.equity else 0.0


class CryptoBookRunner:
    def __init__(self, feed: HyperliquidFeed, book: PaperBook, target_vol: float = 0.10, max_gross: float = 3.0):
        self.feed, self.book = feed, book
        self.target_vol, self.max_gross = target_vol, max_gross
        self.carry_rank_source = _normalize_carry_rank_source(os.getenv("APEX_CRYPTO_BOOK_CARRY_RANK_SOURCE", "hl"))
        self.binance_funding_dir = Path(os.getenv("APEX_CRYPTO_BOOK_BINANCE_FUNDING_DIR", BINANCE_FUNDING_DIR))
        self.journal = Journal(book.dir / "journal.jsonl")
        self.control = Control(book.dir / "control", SimpleNamespace())
        self.flat_reason: Optional[str] = None
        self.stop = False
        self.control.actions.update({"flatten_all": self._flatten, "kill": self._kill,
                                     "flatten_symbol": lambda sym, reason: self._disable(sym, reason)})

    def _flatten(self, reason: str) -> str:
        self.flat_reason = reason
        return "book will go flat this cycle"

    def _kill(self, reason: str) -> str:
        self.flat_reason, self.stop = reason, True
        return "flat and stopping"

    def _disable(self, sym: str, reason: str) -> str:
        self.control.state.disabled_symbols.add(sym)
        return f"{sym} disabled ({reason})"

    def status(self) -> dict:
        s = self.book.state
        return {"equity": round(s.equity, 2), "gross": round(self.book.gross(), 3), "positions": len(s.qty),
                "fees": round(s.fees, 2), "funding_paid": round(s.funding_paid, 2), "last_bar": s.last_bar,
                "control": self.control.state.to_json()}

    def cycle(self, now: Optional[pd.Timestamp] = None) -> dict:
        self.control.poll_inbox(self.journal)
        P, V, F = self.feed.panel(now)
        now_ts = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
        mids, rejected = sanitize_mids(self.feed.mids(), P.ffill().iloc[-1] if len(P) else None)
        s = self.book.state
        warnings = [f"bad mid {c}: {why}" for c, why in rejected.items()] + [f"stale coin {x}" for x in getattr(self.feed, "skipped", [])]
        bar_age_h = (now_ts - (P.index[-1] + pd.Timedelta(hours=1))) / pd.Timedelta(hours=1) if len(P) else float("inf")
        coverage = len(mids) / len(self.feed.coins)
        failed = set(getattr(self.feed, "read_failed", set()))
        # Review of lane F: the panel must cover the coins too. A coin whose read failed this hour counts against it (a delisted coin,
        # skipped as stale, does not); below MIN_COVERAGE nothing trades, and a held coin not read is held as it is, never closed for it.
        panel_cov = len(P.columns) / max(1, len(P.columns) + len(failed - set(P.columns)))
        tradeable = bar_age_h <= MAX_BAR_AGE_H and coverage >= MIN_COVERAGE and panel_cov >= MIN_COVERAGE
        if not tradeable:
            warnings.append(f"no trades: bar age {bar_age_h:.1f} h, coverage {coverage:.0%}, panel {panel_cov:.0%}")
        hold = {c for c in s.qty if c not in P.columns and c in failed}
        if hold:
            warnings.append(f"held as they are, not read this hour: {sorted(hold)}")
        unpriced = [c for c in s.qty if c not in mids]
        if unpriced:
            warnings.append(f"held but unpriced: {unpriced}")
        self.book.mark(mids)
        from ..fsutil import read_parquet_safe
        raw = {c: f["rate"] for c in self.feed.coins
               if (f := read_parquet_safe(self.feed.dir / f"{c}_funding.parquet", warnings)) is not None and "rate" in f}
        paid = self.book.charge_funding(raw)
        day = str(now_ts.date())                         # the cycle's own clock, as everything else here, so a replay counts days the same way
        if day != s.day:
            s.day, s.day_start = day, s.equity
        s.peak = max(s.peak, s.equity)
        lvl = self.control.update_circuit(s.equity, s.peak, s.day_start)
        if lvl is not None:
            self.journal.log("circuit", level=lvl, equity=s.equity)
            if lvl >= 5:
                self.flat_reason = "circuit_level_5"
        cs = self.control.state
        sleeves = [k for k in SLEEVES if k not in cs.disabled_strategies]
        binance_funding = {}
        if self.carry_rank_source == "binance" and "xs_carry" in sleeves:
            binance_funding = {c: frame["fundingRate"] for c in P.columns
                               if (frame := read_parquet_safe(self.binance_funding_dir / f"{c}USDT.parquet", warnings))
                               is not None and "fundingRate" in frame}
        if sleeves:
            w, diag = target_weights(P, V, F, self.target_vol, self.max_gross, sleeves,
                                     carry_rank_source=self.carry_rank_source, binance_funding=binance_funding, as_of=now_ts)
        else:
            w = pd.Series(dtype=float)
            diag = {"carry_rank_source": self.carry_rank_source, "carry_rank_status": "disabled"}
        for c in cs.disabled_symbols:
            if c in w.index:
                w[c] = 0.0
        scale = self.control.size_scale()
        trades = {}
        if self.flat_reason:
            trades = self.book.rebalance(pd.Series(dtype=float), 0.0, mids)
            self.journal.log("flatten", reason=self.flat_reason, trades=trades)
            self.flat_reason = None
            self.control.state.paused = True
        elif not cs.paused and tradeable:
            trades = self.book.rebalance(w, scale, mids, hold)
        s.last_bar = diag.get("last_bar", s.last_bar)
        self.book.save()
        rec = {"equity": round(s.equity, 2), "funding_paid_now": round(paid, 2), "scale": scale, "trades": trades,
               "weights": {k: round(v, 4) for k, v in w.items() if abs(v) > 1e-6}, **diag}
        rec["warnings"] = warnings
        self.journal.log("cycle", **rec)
        for wmsg in warnings:
            self.journal.log("warning", msg=wmsg)
        return rec

    def run(self, every_s: int = 3600, offset_s: int = 90, serve_port: Optional[int] = None):
        """One cycle just after each hour closes (offset gives the venue time to publish the bar)."""
        if serve_port:
            self.control.serve(self.status, port=serve_port, journal=self.journal)
        while not self.stop:
            try:
                rec = self.cycle()
                print(datetime.now(timezone.utc).isoformat(timespec="seconds"), "equity", rec["equity"],
                      "gross", rec.get("gross"), "trades", len(rec["trades"]), flush=True)
            except Exception as e:                       # network blips: log and retry next hour
                self.journal.log("error", error=repr(e))
                print("cycle error:", repr(e), flush=True)
            if self.stop:
                break
            t = time.time()
            time.sleep(every_s - t % every_s + offset_s)
        self.control.close()
