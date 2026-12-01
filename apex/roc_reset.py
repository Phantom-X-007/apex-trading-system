"""V1 `roc_reset`: buy a 50-day rate-of-change reset inside a rising 200-day trend, hold up to 63 sessions. Research only.

Registration: docs/pending/roc_reset_v1.md, written and committed 2026-11-29 before any real-data run. Every constant below is that file's;
a constant that differs from it is a bug here, not a choice. Paper and shadow only: no order, no live file, no key, no network.

python -m apex.roc_reset run [--book crypto|etf|all] [--root DIR]     development of each book, the causality proof first; reports/roc_reset.json
python -m apex.roc_reset run --open-holdout [--book ...]              also the holdout of a book that passed development, once (open_once)
python -m apex.roc_reset proof [--root DIR]                           only the prefix_sha256 causality proof on the real crypto panel

Why. In an established uptrend the trend is the asset's real driver; a 50-day consolidation lets momentum decay to zero without breaking
the trend, and buying there buys the pause below the breakout price. Counterparties: short-horizon profit takers after the run and
mean-reversion traders fading the earlier strength. Long only, so the market's drift is what it can earn by chance: the control is the
same instrument held for the same spells on random dates (cluster 80's long-side bar).

The math (daily bars; a value at t uses bars up to and including t's close):
  ROC50 = close/close[50] - 1;  ROC_PEAK = max(ROC50, 60 bars);  MA200 = mean(close, 200);  MA200_SLOPE = MA200/MA200[20] - 1
  ATR20 = mean(true range, 20);  SIGMA_ROC = std(ROC50 over the trailing year: 365 bars crypto / 252 ETF, at least half present)
  k = SIGMA_ROC / SIGMA_REF with SIGMA_REF = 0.16*sqrt(50/252): every ROC threshold is in units of the instrument's own ROC50 sd, scaled
  so an equity index at 16 % vol reads the clip's percentages. PEAK = PEAK_MIN*k, BAND = RESET_BAND*k, STOP = STOP_ROC*k at entry.
  Entry at t: flat, eligible, close > MA200, MA200_SLOPE > 0, ROC_PEAK >= PEAK, |ROC50| <= BAND, every input finite.
  Exit at s: close < MA200, ROC50 <= -STOP, s - t >= 63, close < max(close since the fill) - TRAIL_ATR*ATR20, no bar, or (fail closed)
  an exit input that is not finite. Decision at the close, fill at the next bar's open.
  Sizing per cell at each decision close: u_i = 1/sigma_i from the 90-bar covariance of held instruments, scaled to 10 % annual book vol,
  each capped at 0.5 of capital and the book at 2x gross; re-set at every open, turnover pays the cost.
  Grid PEAK_MIN {0.10, 0.20} x RESET_BAND {0.02, 0.05} x TRAIL_ATR {3, none}; the judged book is the equal blend of all eight cells.
Costs: crypto 4.5 bp taker + 2/5/10 bp by volume rank (hl_multi._net's tiers) a unit of turnover, Binance funding as paid; ETFs 10 bp a
side and 10 %/yr financing on long notional (cluster 80). Bar and control: docs/pending/roc_reset_v1.md.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

NAME = "roc_reset"
REGISTRATION = "docs/pending/roc_reset_v1.md"

# ------------------------------------------------------------------------------------------------ the rule's constants (registration)
ROC_N = 50
PEAK_N = 60
MA_N = 200
SLOPE_N = 20
ATR_N = 20
SIGMA_REF = 0.16 * math.sqrt(50 / 252)       # 0.071270: an equity index's 50-session return sd at 16 % annual vol
STOP_ROC = 0.10
MAX_HOLD = 63
GRID_PEAK = (0.10, 0.20)
GRID_BAND = (0.02, 0.05)
GRID_TRAIL: Tuple[Optional[float], ...] = (3.0, None)

# sizing
TARGET_VOL = 0.10
COV_N = 90
CAP = 0.50
GROSS_MAX = 2.0

# costs (crypto: hl_edge.PERP_TAKER_BP and hl_multi._net's slippage tiers; ETF: hl_more.ETF_SIDE_BP / ETF_FUNDING)
PERP_TAKER_BP = 4.5
SLIP_TIERS: Tuple[Tuple[int, float], ...] = ((20, 2.0), (50, 5.0))
SLIP_OTHER_BP = 10.0
ETF_SIDE_BP = 10.0
ETF_FUNDING = 0.10
TOP = 100                                    # crypto entry eligibility: broad.eligible's top 100 by 30-day median quote volume

# controls, bar, statistics
CONTROL_DRAWS = 100
SEED = 20261129
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5
MAX_DD = 0.25
MIN_TRADES = 100
CORR_COPY = 0.7
FIRM_SR_SD = 0.91                            # hl_edge.FIRM_SR_SD, the cross-trial Sharpe sd for the deflated Sharpe
PBO_SPLITS = 16

ETF_NAMES = ("SPY", "QQQ", "EWJ", "GLD", "SLV", "CPER", "USO", "UNG", "FXE", "FXY")
MT5_DEMO_NAMES = ("US500", "USTEC", "DE40", "XAUUSD", "XAGUSD", "EURUSD", "USDJPY", "GBPUSD")
MT5_SIDE_BP = 3.5                            # IC Markets raw spread + commission per side in bp
MT5_SWAP_ANNUAL = 0.045                      # Default long financing / swap rate (4.5%/yr)
MT5_TRIPLE_SWAP_WEEKDAY = 2                  # Wednesday triple swap rollover (0=Mon..2=Wed)
MT5_EXECUTION_MODE = "DEMO_ONLY_READ_ONLY_LIVE"
LAB_COINS = ("ADA", "AVAX", "BNB", "BTC", "DOGE", "ETH", "LINK", "SOL", "SUI", "XRP",
             "LTC", "TRX", "XLM", "BCH", "DOT", "UNI", "AAVE", "NEAR", "ARB", "INJ")   # estate_shadow.LAB_COINS
BAYES_LENGTHS = (30, 60, 120)
MA50_N, MA50_COST_BP = 50, 4.5
SCHEMA = "apex.roc_reset.v1"

REPORTS = Path("reports")
OPENED = REPORTS / "roc_reset_holdouts_opened.txt"


@dataclass(frozen=True)
class Market:
    name: str
    periods: int                             # bars a year: annualisation
    year: int                                # SIGMA_ROC's window
    year_min: int                            # ... and the values it needs
    dev: Tuple[str, str]
    hold: Tuple[str, str]


CRYPTO = Market("crypto", 365, 365, 183, ("2022-03-01", "2024-12-31"), ("2025-01-01", "2026-09-30"))
ETF = Market("etf", 252, 252, 126, ("2007-01-03", "2018-12-31"), ("2019-01-01", "2026-09-30"))
MT5 = Market("mt5", 252, 252, 126, ("2015-01-02", "2023-12-31"), ("2024-01-01", "2026-09-30"))
MARKETS = {"crypto": CRYPTO, "etf": ETF, "mt5": MT5}


@dataclass(frozen=True)
class Cell:
    peak_min: float
    band: float
    trail: Optional[float]

    @property
    def key(self) -> str:
        return f"peak{self.peak_min:g}_band{self.band:g}_trail{'none' if self.trail is None else f'{self.trail:g}'}"


GRID: Tuple[Cell, ...] = tuple(Cell(p, b, t) for p in GRID_PEAK for b in GRID_BAND for t in GRID_TRAIL)


@dataclass
class Panel:
    """One book's inputs on one bar index (rows) and instrument list (columns), all float arrays except `elig`.
    cost_bp[t]: bp a unit of turnover filled at the open of t pays; fund[t]: what a unit of long notional held through bar t pays."""
    index: pd.DatetimeIndex
    columns: List[str]
    O: np.ndarray
    H: np.ndarray
    L: np.ndarray
    C: np.ndarray
    elig: np.ndarray
    cost_bp: np.ndarray
    fund: np.ndarray
    market: Market
    fund_doubles: bool = False               # ETF: double cost doubles the financing too (cluster 80)
    extra: Dict[str, object] = field(default_factory=dict)

    @property
    def T(self) -> int:
        return len(self.index)

    def rows(self, a: str, b: str) -> Tuple[int, int]:
        """First and last row inside [a, b] (b's whole day)."""
        lo = int(self.index.searchsorted(pd.Timestamp(a), side="left"))
        hi = int(self.index.searchsorted(pd.Timestamp(b) + pd.Timedelta(days=1), side="left")) - 1
        return lo, hi

    def head(self, last_row: int) -> "Panel":
        """Every input up to and including `last_row`: nothing later exists."""
        n = last_row + 1
        return Panel(self.index[:n], list(self.columns), self.O[:n], self.H[:n], self.L[:n], self.C[:n], self.elig[:n], self.cost_bp[:n],
                     self.fund[:n], self.market, self.fund_doubles, dict(self.extra))


# ------------------------------------------------------------------------------------------------ validation (fail closed)
def validate_index(index: pd.Index) -> pd.DatetimeIndex:
    if not isinstance(index, pd.DatetimeIndex):
        raise ValueError("roc_reset: the bar index must be a DatetimeIndex")
    if index.tz is not None:
        raise ValueError("roc_reset: the bar index must be naive UTC")
    if index.has_duplicates:
        raise ValueError("roc_reset: duplicate bar timestamps")
    if not index.is_monotonic_increasing:
        raise ValueError("roc_reset: bar timestamps are not sorted")
    return index


def validate_prices(x: np.ndarray, what: str) -> np.ndarray:
    x = np.asarray(x, float)
    if np.isinf(x).any():
        raise ValueError(f"roc_reset: {what} holds +/-Inf")
    fin = np.isfinite(x)
    if (x[fin] <= 0).any():
        raise ValueError(f"roc_reset: {what} holds a price at or below zero")
    return x


def validate_finite(x: np.ndarray, what: str) -> np.ndarray:
    x = np.asarray(x, float)
    if np.isinf(x).any():
        raise ValueError(f"roc_reset: {what} holds +/-Inf")
    return x


def make_panel(O: pd.DataFrame, H: pd.DataFrame, L: pd.DataFrame, C: pd.DataFrame, elig: pd.DataFrame, cost_bp: pd.DataFrame,
               fund: pd.DataFrame, market: Market, fund_doubles: bool = False) -> Panel:
    """Aligns every frame to C's index and columns and checks them. NaN is a missing bar (no trade, a forced exit); Inf, a price at or
    below zero, an unsorted or duplicated index all refuse."""
    idx = validate_index(C.index)
    cols = list(C.columns)
    al = lambda F, fill=np.nan: (F.reindex(index=idx, columns=cols) if F is not None else pd.DataFrame(fill, index=idx, columns=cols))
    p = Panel(idx, cols,
              validate_prices(al(O).to_numpy(float), "open"), validate_prices(al(H).to_numpy(float), "high"),
              validate_prices(al(L).to_numpy(float), "low"), validate_prices(C.to_numpy(float), "close"),
              al(elig, False).fillna(False).to_numpy(bool),
              validate_finite(al(cost_bp).to_numpy(float), "cost_bp"), validate_finite(al(fund, 0.0).fillna(0.0).to_numpy(float), "funding"),
              market, fund_doubles)
    return p


# ------------------------------------------------------------------------------------------------ features (pure)
def roc50(C: pd.DataFrame | pd.Series):
    return C / C.shift(ROC_N) - 1


def features(p: Panel) -> Dict[str, np.ndarray]:
    """Every indicator the rule reads, at each bar from bars up to and including it. Windows need all their bars (MA, peak, ATR), so a
    missing bar blocks entries until the window is whole again; SIGMA_ROC needs half its year."""
    C = pd.DataFrame(p.C, index=p.index)
    Hh = pd.DataFrame(p.H, index=p.index)
    Ll = pd.DataFrame(p.L, index=p.index)
    roc = roc50(C)
    peak = roc.rolling(PEAK_N, min_periods=PEAK_N).max()
    ma = C.rolling(MA_N, min_periods=MA_N).mean()
    slope = ma / ma.shift(SLOPE_N) - 1
    prev = C.shift(1)
    tr = np.maximum(np.maximum(Hh - Ll, (Hh - prev).abs()), (Ll - prev).abs())
    atr = tr.rolling(ATR_N, min_periods=ATR_N).mean()
    sig = roc.rolling(p.market.year, min_periods=p.market.year_min).std(ddof=1)
    ret = (C / C.shift(1) - 1).replace([np.inf, -np.inf], np.nan)
    ret0 = ret.fillna(0.0)
    vol = ret0.rolling(COV_N, min_periods=COV_N).std(ddof=1)
    return {"roc": roc.to_numpy(float), "peak": peak.to_numpy(float), "ma": ma.to_numpy(float), "slope": slope.to_numpy(float),
            "atr": atr.to_numpy(float), "k": (sig / SIGMA_REF).to_numpy(float), "ret0": ret0.to_numpy(float), "vol": vol.to_numpy(float)}


def entry_ok(f: Dict[str, np.ndarray], p: Panel, d: int, cell: Cell) -> np.ndarray:
    """The entry test at the close of bar d for every instrument (flatness is the caller's)."""
    c, ma, roc, k = p.C[d], f["ma"][d], f["roc"][d], f["k"][d]
    with np.errstate(invalid="ignore"):
        ok = (p.elig[d] & np.isfinite(c) & np.isfinite(ma) & np.isfinite(f["slope"][d]) & np.isfinite(roc) & np.isfinite(f["peak"][d])
              & np.isfinite(k) & (k > 0) & np.isfinite(f["vol"][d]) & (f["vol"][d] > 0)
              & (c > ma) & (f["slope"][d] > 0) & (f["peak"][d] >= cell.peak_min * k) & (np.abs(roc) <= cell.band * k))
        if cell.trail is not None:
            ok &= np.isfinite(f["atr"][d])
    return ok


@dataclass
class CellRun:
    X: np.ndarray                            # X[d, i]: hold i over the next bar, decided at the close of d
    trades: List[Tuple[int, int, Optional[int], str]]   # (instrument, entry decision row, exit decision row or None, why)


EXIT_REASONS = ("no_bar", "not_finite", "below_ma200", "roc_stop", "max_hold", "trail_atr")


def cell_positions(p: Panel, f: Dict[str, np.ndarray], cell: Cell) -> CellRun:
    """The cell's state machine over every bar, causal: row d reads bars up to d only."""
    T, N = p.C.shape
    X = np.zeros((T, N), bool)
    inpos = np.zeros(N, bool)
    t0 = np.zeros(N, int)
    stop = np.zeros(N)
    hi = np.full(N, np.nan)
    trades: List[Tuple[int, int, Optional[int], str]] = []
    for d in range(T):
        c = p.C[d]
        exited = np.zeros(N, bool)
        if inpos.any():
            have = np.isfinite(c)
            hi = np.where(inpos & have, np.fmax(hi, c), hi)
            ma, roc, atr = f["ma"][d], f["roc"][d], f["atr"][d]
            bad = ~np.isfinite(ma) | ~np.isfinite(roc) | (~np.isfinite(atr) if cell.trail is not None else False)
            with np.errstate(invalid="ignore"):
                why = np.full(N, "", dtype=object)
                rules = [("no_bar", ~have), ("not_finite", have & bad), ("below_ma200", c < ma), ("roc_stop", roc <= -stop),
                         ("max_hold", (d - t0) >= MAX_HOLD)]
                if cell.trail is not None:
                    rules.append(("trail_atr", c < hi - cell.trail * atr))
                for name, hit in rules:
                    sel = inpos & (why == "") & np.asarray(hit, bool)
                    why[sel] = name
            ex = inpos & (why != "")
            for i in np.flatnonzero(ex):
                trades.append((int(i), int(t0[i]), int(d), str(why[i])))
            inpos &= ~ex
            exited = ex
        new = ~inpos & ~exited & entry_ok(f, p, d, cell)
        if new.any():
            inpos |= new
            t0[new] = d
            stop[new] = STOP_ROC * f["k"][d][new]
            hi[new] = np.nan
        X[d] = inpos
    for i in np.flatnonzero(inpos):
        trades.append((int(i), int(t0[i]), None, "open"))
    trades.sort(key=lambda x: (x[1], x[0]))
    return CellRun(X, trades)


# ------------------------------------------------------------------------------------------------ sizing (pure)
def size_row(win: np.ndarray, periods: int) -> np.ndarray:
    """Weights for the held instruments from their trailing returns (rows = bars, columns = instruments): inverse vol, scaled to the
    target book vol on the full covariance, each capped, the book's gross capped."""
    n = win.shape[1]
    S = np.atleast_2d(np.cov(win, rowvar=False, ddof=1)) if win.shape[0] > 1 else np.zeros((n, n))
    sig = np.sqrt(np.clip(np.diag(S), 0.0, None))
    u = np.where(sig > 0, 1.0 / np.where(sig > 0, sig, 1.0), 0.0)
    bv = float(np.sqrt(max(u @ S @ u, 0.0)))
    if not np.isfinite(bv) or bv <= 0:
        return np.zeros(n)
    w = np.minimum(CAP, u * (TARGET_VOL / math.sqrt(periods)) / bv)
    g = float(w.sum())
    if g > GROSS_MAX:
        w = w * (GROSS_MAX / g)
    return w


def cell_weights(X: np.ndarray, ret0: np.ndarray, periods: int) -> np.ndarray:
    """W[d]: the weights decided at the close of d for X[d]'s instruments, from the COV_N bars ending at d."""
    T, N = X.shape
    W = np.zeros((T, N))
    for d in np.flatnonzero(X.any(axis=1)):
        idx = np.flatnonzero(X[d])
        lo = max(0, d - COV_N + 1)
        W[d, idx] = size_row(ret0[lo:d + 1][:, idx], periods)
    return W


# ------------------------------------------------------------------------------------------------ the book (pure)
def book_pnl(p: Panel, W: np.ndarray, delay: int = 0, cost_mult: float = 1.0) -> pd.DataFrame:
    """Daily gross, cost, funding and net of weights W (decided at each close), filled at the next open (delay more bars late)."""
    T, N = W.shape
    Wd = np.zeros_like(W)
    if delay < T:
        Wd[delay:] = W[:T - delay]
    new = np.zeros_like(W)
    prev = np.zeros_like(W)
    new[1:] = Wd[:-1]                        # decided at t-1, filled at the open of t
    prev[2:] = Wd[:-2]                       # decided at t-2, held overnight into t
    C, O = p.C, p.O
    Cp = np.vstack([np.full((1, N), np.nan), C[:-1]])
    Oe = np.where(np.isfinite(O), O, Cp)
    with np.errstate(invalid="ignore", divide="ignore"):
        g = np.nan_to_num(Oe / Cp - 1.0, nan=0.0, posinf=0.0, neginf=0.0)
        h = np.nan_to_num(C / Oe - 1.0, nan=0.0, posinf=0.0, neginf=0.0)
    gross = (prev * g + new * (1.0 + g) * h).sum(axis=1)
    bp = np.vstack([p.cost_bp[:1], p.cost_bp[:-1]])          # the decision bar's cost tier (row 0 has no turnover)
    bp = np.where(np.isfinite(bp), bp, SLIP_OTHER_BP + PERP_TAKER_BP)   # an unknown tier pays the dearest crypto tier
    cost = (np.abs(new - prev) * bp * 1e-4).sum(axis=1) * cost_mult
    fmult = cost_mult if p.fund_doubles else 1.0
    funding = (new * p.fund).sum(axis=1) * fmult
    out = pd.DataFrame({"gross": gross, "cost": cost, "funding": funding}, index=p.index)
    out["net"] = out["gross"] - out["cost"] - out["funding"]
    out["held"] = (new != 0).sum(axis=1)
    out["gross_exposure"] = new.sum(axis=1)
    return out


@dataclass
class BookRun:
    cells: Dict[str, CellRun]
    weights: Dict[str, np.ndarray]
    pnl: Dict[str, pd.DataFrame]
    blend: pd.Series


def run_book(p: Panel, delay: int = 0, cost_mult: float = 1.0, f: Optional[Dict[str, np.ndarray]] = None,
             cells: Optional[Dict[str, CellRun]] = None, grid: Sequence[Cell] = GRID) -> BookRun:
    f = features(p) if f is None else f
    cells = {c.key: cell_positions(p, f, c) for c in grid} if cells is None else cells
    weights = {k: cell_weights(r.X, f["ret0"], p.market.periods) for k, r in cells.items()}
    pnl = {k: book_pnl(p, W, delay, cost_mult) for k, W in weights.items()}
    blend = pd.concat({k: x["net"] for k, x in pnl.items()}, axis=1).mean(axis=1)
    return BookRun(cells, weights, pnl, blend)


def record_window(run: BookRun, lo: int, hi: int) -> Tuple[int, int]:
    """From the first row in [lo, hi] at which any cell holds a position, to hi (hl_multi's convention: the record starts when live)."""
    held = np.zeros(hi - lo + 1, bool)
    for x in run.pnl.values():
        held |= x["held"].to_numpy()[lo:hi + 1] > 0
    return (lo + int(np.argmax(held)), hi) if held.any() else (hi, hi)


# ------------------------------------------------------------------------------------------------ the control (pure)
def present_run(C: np.ndarray) -> np.ndarray:
    """run[r, i]: how many consecutive bars from r on have a close (0 where r has none)."""
    T, N = C.shape
    have = np.isfinite(C)
    run = np.zeros((T + 1, N), int)
    for r in range(T - 1, -1, -1):
        run[r] = np.where(have[r], run[r + 1] + 1, 0)
    return run[:T]


def spells_in(trades: Iterable[Tuple[int, int, Optional[int], str]], T: int, lo: int, hi: int) -> List[Tuple[int, int]]:
    """(instrument, length in held rows inside [lo, hi]) of every round trip that holds inside the period."""
    out = []
    for i, t, s, _ in trades:
        end = (T if s is None else s) - 1                       # last row of X held
        a, b = max(t, lo), min(end, hi)
        if b >= a:
            out.append((i, b - a + 1))
    return out


def random_spell_X(spells: Sequence[Tuple[int, int]], valid: np.ndarray, run: np.ndarray, lo: int, hi: int,
                   rng: np.random.Generator) -> np.ndarray:
    """The control: each spell's instrument held for the same number of rows from a random start in [lo, hi] at which it is valid, the whole
    spell inside [lo, hi], with a close on every bar to one past the spell's exit fill (to the panel's end at most). Spells may overlap;
    they merge. A spell with no such start is left out."""
    T, N = valid.shape
    X = np.zeros((T, N), bool)
    for i, L in spells:
        need = np.minimum(L + 2, T - np.arange(T))
        ok = valid[:, i] & (run[:, i] >= need)
        ok[:lo] = False
        ok[max(lo, hi - L + 2):] = False                                       # the spell's last held row is at most hi
        cand = np.flatnonzero(ok)
        if not len(cand):
            continue
        s = int(cand[int(rng.integers(len(cand)))])
        X[s:min(s + L, T), i] = True
    return X


def control_sharpes(p: Panel, run: BookRun, f: Dict[str, np.ndarray], lo: int, hi: int, rec: Tuple[int, int], draws: int = CONTROL_DRAWS,
                    seed: int = SEED) -> np.ndarray:
    valid = p.elig & np.isfinite(p.C)
    pr = present_run(p.C)
    keys = list(run.cells)
    spells = {k: spells_in(run.cells[k].trades, p.T, lo, hi) for k in keys}
    out = []
    for d in range(draws):
        nets = []
        for j, k in enumerate(keys):
            rng = np.random.default_rng([seed, d, j])
            Xc = random_spell_X(spells[k], valid, pr, lo, hi, rng)
            nets.append(book_pnl(p, cell_weights(Xc, f["ret0"], p.market.periods))["net"])
        b = pd.concat(nets, axis=1).mean(axis=1).iloc[rec[0]:rec[1] + 1]
        out.append(sharpe(b, p.market.periods))
    return np.array(out)


# ------------------------------------------------------------------------------------------------ causality (prefix_sha256)
def _norm_bytes(a: np.ndarray) -> bytes:
    a = np.asarray(a)
    if a.dtype == bool:
        return np.ascontiguousarray(a.astype(np.uint8)).tobytes()
    x = np.asarray(a, np.float64).copy()
    x[~np.isfinite(x)] = np.nan
    x = np.where(np.isnan(x), np.float64(-1.2345e300), x)             # one fixed pattern for every non-finite value
    return np.ascontiguousarray(x).tobytes()


def prefix_sha256(frames: Dict[str, np.ndarray], last_row: int) -> str:
    """SHA-256 over every frame's rows up to and including last_row, keys in sorted order: equal hashes mean equal decisions to that row."""
    h = hashlib.sha256()
    for k in sorted(frames):
        h.update(k.encode())
        h.update(_norm_bytes(np.asarray(frames[k])[:last_row + 1]))
    return h.hexdigest()


def decision_frames(run: BookRun) -> Dict[str, np.ndarray]:
    out: Dict[str, np.ndarray] = {}
    for k, r in run.cells.items():
        out[f"{k}/X"] = r.X
        out[f"{k}/W"] = run.weights[k]
    return out


def shuffle_after(p: Panel, cut_row: int, seed: int = SEED) -> Panel:
    """A copy of the panel whose every input after cut_row is permuted in time, column by column (prices, eligibility, costs, funding)."""
    rng = np.random.default_rng([seed, 7])
    T = p.T
    perm = cut_row + 1 + rng.permutation(T - cut_row - 1) if cut_row + 1 < T else np.arange(0)

    def sh(a: np.ndarray) -> np.ndarray:
        b = a.copy()
        if len(perm):
            b[cut_row + 1:] = a[perm]
        return b
    return Panel(p.index, list(p.columns), sh(p.O), sh(p.H), sh(p.L), sh(p.C), sh(p.elig), sh(p.cost_bp), sh(p.fund), p.market,
                 p.fund_doubles, dict(p.extra))


def causality_proof(p: Panel, cut_row: int, grid: Sequence[Cell] = GRID) -> dict:
    a = run_book(p, grid=grid)
    b = run_book(shuffle_after(p, cut_row), grid=grid)
    fa, fb = decision_frames(a), decision_frames(b)
    ha, hb = prefix_sha256(fa, cut_row), prefix_sha256(fb, cut_row)
    pa = prefix_sha256({"blend": a.blend.to_numpy()}, cut_row)
    pb = prefix_sha256({"blend": b.blend.to_numpy()}, cut_row)
    full_differs = prefix_sha256(fa, p.T - 1) != prefix_sha256(fb, p.T - 1)
    return {"cut": str(p.index[cut_row].date()), "decisions_sha256_through_cut": ha, "after_future_shuffle": hb,
            "pnl_sha256_through_cut": pa, "pnl_after_future_shuffle": pb, "prefix_equal": bool(ha == hb and pa == pb),
            "future_changed_something": bool(full_differs)}


# ------------------------------------------------------------------------------------------------ measuring
def max_dd(r: pd.Series) -> float:
    if not len(r):
        return 0.0
    eq = (1 + r.fillna(0.0)).cumprod()
    return float((1 - eq / eq.cummax()).max())


def stats(r: pd.Series, periods: int, trials: Optional[int] = None) -> dict:
    r = r.fillna(0.0)
    out = {"days": int(len(r)), "start": str(r.index[0].date()) if len(r) else None, "end": str(r.index[-1].date()) if len(r) else None,
           "sharpe": round(sharpe(r, periods), 3), "ann_return": round(float(r.mean() * periods), 4),
           "ann_vol": round(float(r.std(ddof=1) * math.sqrt(periods)), 4) if len(r) > 1 else 0.0,
           "total": round(float((1 + r).prod() - 1), 4), "max_dd": round(max_dd(r), 4)}
    if trials is not None and len(r) > 10:
        out["psr"] = round(probabilistic_sharpe(r), 3)
        out["dsr"] = round(deflated_sharpe(r, int(trials), FIRM_SR_SD ** 2 / periods), 3)
        out["dsr_trials"] = int(trials)
        try:
            from .portfolio import block_bootstrap_mdd
            out["mc95_dd"] = round(float(block_bootstrap_mdd(r, block=20).get("mdd_p95", float("nan"))), 4)
        except Exception as e:                                          # reported, never a pass
            out["mc95_dd"] = f"not computed: {type(e).__name__}"
    out["by_year"] = {str(y): round(sharpe(g, periods), 2) for y, g in r.groupby(r.index.year)} if len(r) else {}
    return out


def trades_entered(cr: CellRun, lo: int, hi: int) -> int:
    return int(sum(1 for _, t, _, _ in cr.trades if lo <= t <= hi))


def exit_mix(cr: CellRun, lo: int, hi: int) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for _, t, _, why in cr.trades:
        if lo <= t <= hi:
            out[why] = out.get(why, 0) + 1
    return out


def pbo(run: BookRun, rec: Tuple[int, int]) -> dict:
    try:
        from .validation.overfit import pbo_cscv
        M = np.column_stack([x["net"].to_numpy()[rec[0]:rec[1] + 1] for x in run.pnl.values()])
        if M.shape[0] < 2 * PBO_SPLITS or np.allclose(M.std(axis=0), 0):
            return {"pbo": None, "note": "too few days or flat cells"}
        res = pbo_cscv(M, n_splits=PBO_SPLITS)
        return {k: round(float(v), 3) if isinstance(v, float) else v for k, v in res.items()}
    except Exception as e:
        return {"pbo": None, "note": f"{type(e).__name__}: {str(e)[:120]}"}


def measure(p: Panel, a: str, b: str, draws: int = CONTROL_DRAWS, trials: Optional[int] = None) -> dict:
    """The period's verdict inputs: blend, stresses, cells, control. p must hold no bar after b's day."""
    lo, hi = p.rows(a, b)
    if hi < lo:
        raise ValueError(f"roc_reset: no bars in {a}..{b}")
    f = features(p)
    base = run_book(p, f=f)
    rec = record_window(base, lo, hi)
    cut = lambda s: s.iloc[rec[0]:rec[1] + 1]
    late = run_book(p, delay=1, f=f, cells=base.cells)
    double = run_book(p, cost_mult=2.0, f=f, cells=base.cells)
    ctrl = control_sharpes(p, base, f, lo, hi, rec, draws) if draws else np.array([])
    per_cell = {}
    for k, cr in base.cells.items():
        x = cut(base.pnl[k])
        per_cell[k] = {"sharpe": round(sharpe(x["net"], p.market.periods), 3), "ann_return": round(float(x["net"].mean() * p.market.periods), 4),
                       "max_dd": round(max_dd(x["net"]), 4), "trades": trades_entered(cr, lo, hi), "exits": exit_mix(cr, lo, hi),
                       "avg_held": round(float(x["held"].mean()), 2), "avg_gross": round(float(x["gross_exposure"].mean()), 3),
                       "late_sharpe": round(sharpe(cut(late.pnl[k])["net"], p.market.periods), 3),
                       "double_cost_sharpe": round(sharpe(cut(double.pnl[k])["net"], p.market.periods), 3)}
    tr = [v["trades"] for v in per_cell.values()]
    blend = cut(base.blend)
    comp = {c: round(float(np.mean([cut(base.pnl[k])[c].mean() for k in base.pnl]) * p.market.periods), 5) for c in ("gross", "cost", "funding")}
    return {"period": [a, b], "record": [str(p.index[rec[0]].date()), str(p.index[rec[1]].date())],
            "blend": stats(blend, p.market.periods, trials),
            "late_sharpe": round(sharpe(cut(late.blend), p.market.periods), 3),
            "double_cost_sharpe": round(sharpe(cut(double.blend), p.market.periods), 3),
            "trades_median_cell": float(np.median(tr)) if tr else 0.0, "trades_by_cell": dict(zip(per_cell, tr)),
            "annual_components_mean_cell": comp,
            "control": {"draws": int(len(ctrl)), "seed": SEED, "mean": round(float(ctrl.mean()), 3) if len(ctrl) else None,
                        "sd": round(float(ctrl.std(ddof=1)), 3) if len(ctrl) > 1 else None,
                        "p95": round(float(np.percentile(ctrl, 95)), 3) if len(ctrl) else None},
            "cells": per_cell, "pbo_cscv": pbo(base, rec), "_blend_series": blend}


def passes_dev(m: dict) -> dict:
    s, c = m["blend"]["sharpe"], m["control"]
    cond = {"sharpe_above_0.75": s > DEV_SHARPE, "late_sharpe_above_0": m["late_sharpe"] > 0, "double_cost_sharpe_above_0": m["double_cost_sharpe"] > 0,
            "above_control_mean_plus_2sd": c["mean"] is not None and c["sd"] is not None and s > c["mean"] + 2 * c["sd"],
            "max_dd_under_25pct": m["blend"]["max_dd"] < MAX_DD, "at_least_100_trades": m["trades_median_cell"] >= MIN_TRADES}
    return {"conditions": cond, "pass": bool(all(cond.values()))}


def passes_holdout(m: dict) -> dict:
    cond = {"sharpe_above_0.5": m["blend"]["sharpe"] > HOLD_SHARPE, "late_sharpe_above_0": m["late_sharpe"] > 0,
            "double_cost_sharpe_above_0": m["double_cost_sharpe"] > 0}
    return {"conditions": cond, "pass": bool(all(cond.values()))}


def correlations(blend: pd.Series, refs: Dict[str, pd.Series]) -> Dict[str, object]:
    out: Dict[str, object] = {}
    for k, s in refs.items():
        if s is None or isinstance(s, str):
            out[k] = s if isinstance(s, str) else "not computed"
            continue
        j = pd.concat({"a": blend, "b": s}, axis=1).dropna()
        out[k] = round(float(j["a"].corr(j["b"])), 3) if len(j) > 20 and j["a"].std() > 0 and j["b"].std() > 0 else None
    out["copy_threshold"] = CORR_COPY
    out["is_copy"] = bool(any(isinstance(v, float) and v > CORR_COPY for k, v in out.items() if k not in ("copy_threshold",)))
    return out


# ------------------------------------------------------------------------------------------------ bar hygiene (pure; amendment 2026-11-29)
BAR_RANGE_TOL = 0.005                        # a close or open more than 0.5 % outside its own bar's [low, high] is a corrupted row


def clean_bars(O: pd.DataFrame, H: pd.DataFrame, L: pd.DataFrame, C: pd.DataFrame, V: Optional[pd.DataFrame]):
    """Amendment 2026-11-29, after the first development read found data/etf_live/GLD_D1.csv's 2010-04-15 row with its volume written into
    the close (1.095e7 against a high of 113.71) and CPER's zero-volume stale prints (13.05 between trades near 19.5): a bar whose close
    or open lies outside its own [low, high] by more than BAR_RANGE_TOL, or whose traded volume is zero, is no bar (every field NaN), so
    the rule treats it as missing (no entry, a forced exit). Applied identically to both books. Returns the cleaned frames and counts."""
    with np.errstate(invalid="ignore"):
        hi, lo = H * (1 + BAR_RANGE_TOL), L * (1 - BAR_RANGE_TOL)
        known = H.notna() & L.notna()
        corrupt = known & ((C > hi) | (C < lo) | (O.notna() & ((O > hi) | (O < lo))))
        idle = (V.reindex_like(C) <= 0) & C.notna() if V is not None else pd.DataFrame(False, index=C.index, columns=C.columns)
    bad = (corrupt | idle).fillna(False)
    m = lambda X: X.mask(bad)
    return m(O), m(H), m(L), m(C), {"corrupt_rows": int(corrupt.to_numpy().sum()), "zero_volume_rows": int(idle.to_numpy().sum())}


# ------------------------------------------------------------------------------------------------ data (I/O only below this line)
def slip_bp_from_rank(rank: pd.DataFrame) -> pd.DataFrame:
    """hl_multi._net's tiers on broad.eligible's rank; no rank pays the top tier."""
    r = rank.to_numpy(float)
    out = np.full(r.shape, SLIP_OTHER_BP)
    with np.errstate(invalid="ignore"):
        for lim, bp in reversed(SLIP_TIERS):
            out = np.where(r <= lim, bp, out)
    return pd.DataFrame(out, index=rank.index, columns=rank.columns)


def load_crypto(cache: Path = Path("data/universe"), ohlcv: Path = Path("data/universe_ohlcv")) -> Panel:
    from .broad import eligible, load_universe
    P, Q, F = load_universe(str(cache), start="2022-01-01")
    P = P.sort_index()
    P = P[~P.index.duplicated(keep="last")]
    O, Hh, Ll = {}, {}, {}
    for c in P.columns:
        f = ohlcv / f"{c}.parquet"
        if f.exists():
            d = pd.read_parquet(f)
            d = d[~d.index.duplicated(keep="last")]
            O[c], Hh[c], Ll[c] = d["open"], d["high"], d["low"]
    rf = lambda D: (pd.concat(D, axis=1).reindex(index=P.index, columns=P.columns) if D
                    else pd.DataFrame(np.nan, index=P.index, columns=P.columns))
    O, Hh, Ll = rf(O), rf(Hh), rf(Ll)
    Q = Q.reindex_like(P)
    elig, _ = eligible(P, Q, TOP)                                             # eligibility on the files as they are (volume ranks)
    _, rank = eligible(P, Q, 10_000)
    cost = slip_bp_from_rank(rank) + PERP_TAKER_BP
    O, Hh, Ll, Cc, hyg = clean_bars(O, Hh, Ll, P, Q)
    p = make_panel(O, Hh, Ll, Cc, elig.fillna(False), cost, F.reindex_like(P), CRYPTO, fund_doubles=False)
    p.extra["source"] = {"closes": str(cache), "ohlc": str(ohlcv), "instruments": len(P.columns),
                         "with_ohlc": int(O.notna().any().sum()), "first": str(P.index[0].date()), "last": str(P.index[-1].date()),
                         "bar_hygiene": hyg}
    return p


def load_etf(root: Path = Path("data/etf_live"), names: Sequence[str] = ETF_NAMES) -> Panel:
    frames = {}
    for n in names:
        d = pd.read_csv(root / f"{n}_D1.csv", parse_dates=["time"]).set_index("time").sort_index()
        frames[n] = d[~d.index.duplicated(keep="last")]
    idx = pd.DatetimeIndex(sorted(set().union(*[set(d.index) for d in frames.values()])))
    g = lambda col: pd.DataFrame({n: d[col] for n, d in frames.items()}).reindex(idx)
    O, Hh, Ll, C, hyg = clean_bars(g("open"), g("high"), g("low"), g("close"), g("volume"))
    days = pd.Series(idx, index=idx).diff().dt.days.fillna(1.0)
    fund = pd.DataFrame(np.repeat((ETF_FUNDING * days.to_numpy() / 365.0)[:, None], len(names), axis=1), index=idx, columns=list(names))
    cost = pd.DataFrame(ETF_SIDE_BP, index=idx, columns=list(names))
    p = make_panel(O, Hh, Ll, C, C.notna(), cost, fund, ETF, fund_doubles=True)
    p.extra["source"] = {"root": str(root), "names": list(names), "first": str(idx[0].date()), "last": str(idx[-1].date()), "bar_hygiene": hyg,
                         "cluster_80_standin_declared": True}
    return p


def build_mt5_demo_panel(
    frames: Mapping[str, pd.DataFrame],
    *,
    swap_rates_annual: Optional[Mapping[str, float]] = None,
    side_bp: float = MT5_SIDE_BP,
    triple_swap_wednesday: bool = True,
) -> Panel:
    """Build an IC Markets MT5 demo-history Panel with broker spread+commission and swap/financing (pure)."""
    if not frames:
        raise ValueError("roc_reset: MT5 demo frames mapping must be non-empty")
    if not math.isfinite(float(side_bp)) or float(side_bp) < 0:
        raise ValueError("roc_reset: MT5 side_bp must be finite and non-negative")
    cleaned: Dict[str, pd.DataFrame] = {}
    for sym, df in sorted(frames.items()):
        if not isinstance(df.index, pd.DatetimeIndex):
            raise ValueError(f"roc_reset: MT5 symbol {sym} must have a DatetimeIndex")
        d = df.sort_index()
        if d.index.tz is not None:
            d = d.copy()
            d.index = d.index.tz_convert("UTC").tz_localize(None)
        cleaned[sym] = d[~d.index.duplicated(keep="last")]
    names = list(cleaned.keys())
    idx = pd.DatetimeIndex(sorted(set().union(*[set(d.index) for d in cleaned.values()])))
    g = lambda col: pd.DataFrame({n: cleaned[n][col] for n in names if col in cleaned[n]}).reindex(index=idx, columns=names)
    vol = g("volume") if any("volume" in cleaned[n] for n in names) else None
    O, Hh, Ll, C, hyg = clean_bars(g("open"), g("high"), g("low"), g("close"), vol)
    swap_map = dict(swap_rates_annual or {})
    wed_mult = np.where(idx.weekday == MT5_TRIPLE_SWAP_WEEKDAY, 3.0, 1.0) if triple_swap_wednesday else np.ones(len(idx))
    day_frac = wed_mult / 365.0
    fund_cols: Dict[str, np.ndarray] = {}
    for sym in names:
        ann = float(swap_map.get(sym, MT5_SWAP_ANNUAL))
        if not math.isfinite(ann):
            raise ValueError(f"roc_reset: non-finite swap rate for MT5 symbol {sym}")
        fund_cols[sym] = ann * day_frac
    fund = pd.DataFrame(fund_cols, index=idx, columns=names)
    cost = pd.DataFrame(float(side_bp), index=idx, columns=names)
    p = make_panel(O, Hh, Ll, C, C.notna(), cost, fund, MT5, fund_doubles=True)
    p.extra["source"] = {
        "venue": "ic_markets_mt5_demo",
        "mt5_execution_mode": MT5_EXECUTION_MODE,
        "names": names,
        "first": str(idx[0].date()),
        "last": str(idx[-1].date()),
        "side_bp": float(side_bp),
        "triple_swap_wednesday": bool(triple_swap_wednesday),
        "bar_hygiene": hyg,
    }
    return p


def load_mt5_demo(
    root: Path = Path("data/mt5_demo"),
    names: Sequence[str] = MT5_DEMO_NAMES,
    swap_rates_annual: Optional[Mapping[str, float]] = None,
) -> Panel:
    """Read-only loader for IC Markets MT5 demo terminal daily exports (`<SYM>_D1.csv` or `<SYM>.parquet`)."""
    frames: Dict[str, pd.DataFrame] = {}
    for n in names:
        csv_p = root / f"{n}_D1.csv"
        pq_p = root / f"{n}.parquet"
        if csv_p.is_file():
            d = pd.read_csv(csv_p, parse_dates=["time"]).set_index("time").sort_index()
            frames[n] = d[~d.index.duplicated(keep="last")]
        elif pq_p.is_file():
            d = pd.read_parquet(pq_p).sort_index()
            frames[n] = d[~d.index.duplicated(keep="last")]
    if not frames:
        raise FileNotFoundError(f"no IC Markets MT5 demo history found under {root}")
    p = build_mt5_demo_panel(frames, swap_rates_annual=swap_rates_annual)
    p.extra["source"]["root"] = str(root)
    return p


def ma50_replay(cache: Path = Path("data/universe"), coins: Sequence[str] = LAB_COINS) -> pd.Series:
    """ma50_trend's rule on the lab coins' Binance daily closes: 1/20 a coin, long while above the 50-day average, 4.5 bp a switch,
    Binance funding while long (apex/fund/ma_trend.signal)."""
    from .fund.ma_trend import signal
    tot = None
    for c in coins:
        f = cache / f"{c}USDT.parquet"
        if not f.exists():
            continue
        d = pd.read_parquet(f).sort_index()
        d = d[~d.index.duplicated(keep="last")]
        pos = signal(d["close"].astype(float), MA50_N).shift(1).fillna(0.0)
        net = pos * d["close"].pct_change().fillna(0.0) - pos * d["funding"].fillna(0.0) - pos.diff().abs().fillna(pos.abs()) * MA50_COST_BP * 1e-4
        tot = net if tot is None else tot.add(net, fill_value=0.0)
    if tot is None:
        raise FileNotFoundError("no lab coin in data/universe")
    return tot / len(coins)


def bayes_band_replay(coins: Sequence[str] = LAB_COINS, roots: Sequence[Path] = (Path("data/lab/test"), Path("data/lab/build"))) -> pd.Series:
    """bayes_band's book (band_vt on 4-hour bars, lengths 30/60/120 blended, fixed slots) on data/lab hourly bars of the lab coins."""
    from . import bayes_v2 as bv
    tot = None
    for c in coins:
        parts = [pd.read_parquet(r / f"{c}.parquet") for r in roots if (r / f"{c}.parquet").exists()]
        if not parts:
            continue
        raw = pd.concat(parts).sort_index()
        raw = raw[~raw.index.duplicated(keep="last")]
        raw = raw.assign(volume=raw["volume"].fillna(1.0) if "volume" in raw else 1.0)
        rate = bv.funding(c)
        for n in BAYES_LENGTHS:
            d, w = bv.positions(raw, "band_vt", n, "4h")
            x = bv.continuous_daily(d, w, rate)
            tot = x if tot is None else tot.add(x, fill_value=0.0)
    if tot is None:
        raise FileNotFoundError("no lab coin in data/lab")
    return tot / (len(coins) * len(BAYES_LENGTHS))


def _trials() -> int:
    from . import trials
    return int(trials.REGISTRY_TRIALS)


def _clean(m: dict) -> dict:
    return {k: v for k, v in m.items() if not k.startswith("_")}


def _to_decimal_safe(obj: Any) -> Any:
    """Recursively convert floats to fixed-point decimal strings so sealed snapshots carry zero floats."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            return None
        return format(obj.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        if not math.isfinite(v):
            return None
        return format(Decimal(str(v)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, Mapping):
        return {str(k): _to_decimal_safe(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_to_decimal_safe(item) for item in obj]
    return str(obj)


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


def _snapshot_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in {"snapshot_sha256", "content_sha256"}}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_roc_reset_sealed_snapshot(
    books_report: Mapping[str, Any],
    *,
    as_of_iso: str,
) -> dict[str, Any]:
    """Seal a V1 roc_reset multi-universe report into a zero-float canonical SHA-256 snapshot."""
    if not isinstance(as_of_iso, str) or not as_of_iso.strip():
        raise ValueError("roc_reset: as_of_iso must be a non-empty ISO string")
    doc: dict[str, Any] = _to_decimal_safe({
        "schema": SCHEMA,
        "study": NAME,
        "registration": REGISTRATION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "mt5_execution_mode": MT5_EXECUTION_MODE,
        "as_of_iso": as_of_iso.strip(),
        "supported_universes": ["crypto", "etf", "mt5"],
        "books": dict(books_report),
    })
    digest = _snapshot_sha256(doc)
    doc["snapshot_sha256"] = digest
    doc["content_sha256"] = digest
    return doc


def verify_roc_reset_sealed_snapshot(doc: Any) -> bool:
    """Verify V1 roc_reset sealed snapshot flags, zero raw floats, and SHA-256 digests."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if (
        doc.get("paper_shadow_only") is not True
        or doc.get("live_order_capable") is not False
        or doc.get("execution_mode") != EXECUTION_MODE
    ):
        return False
    if _has_raw_float(doc):
        return False
    snap = doc.get("snapshot_sha256")
    cont = doc.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    expected = _snapshot_sha256(doc)
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)


def run_market(which: str, open_holdout: bool = False, reports: Path = REPORTS, draws: int = CONTROL_DRAWS,
               opened: Optional[Path] = None, *, panel: Optional[Panel] = None,
               reference_returns: Optional[Mapping[str, pd.Series]] = None) -> dict:
    m = MARKETS[which]
    if panel is not None:
        full = panel
    elif which == "crypto":
        full = load_crypto()
    elif which == "etf":
        full = load_etf()
    elif which == "mt5":
        full = load_mt5_demo()
    else:
        raise ValueError(f"roc_reset: unknown universe {which!r}")
    control_scheme = (
        "cluster_80_spell_matched"
        if which == "etf"
        else ("mt5_demo_spell_matched" if which == "mt5" else "crypto_spell_matched")
    )
    out: dict = {"book": which, "source": full.extra.get("source"), "periods": {"development": list(m.dev), "holdout": list(m.hold)},
                 "holdout_status": "locked", "cluster_80_standin_declared": bool(which == "etf"),
                 "control_scheme": control_scheme}
    if which == "mt5":
        out["mt5_execution_mode"] = MT5_EXECUTION_MODE
    trials = _trials()
    _, dev_hi = full.rows(*m.dev)
    dev_p = full.head(dev_hi)                                                   # nothing after development's last day exists
    dev_lo = dev_p.rows(*m.dev)[0]
    cut_row = dev_lo + (dev_hi - dev_lo) // 2                                   # the middle of development
    proof = causality_proof(dev_p, cut_row)
    out["causality_proof"] = proof
    print(f"{NAME}[{which}] causality proof (cut {proof['cut']}): prefix equal {proof['prefix_equal']}, future changed {proof['future_changed_something']}",
          flush=True)
    if not proof["prefix_equal"]:
        out["status"] = "refused: the prefix_sha256 causality proof failed; nothing was scored"
        return out
    dev = measure(dev_p, *m.dev, draws=draws, trials=trials)
    out["development"] = _clean(dev)
    if reference_returns is not None:
        out["development"]["correlation"] = correlations(dev["_blend_series"], dict(reference_returns))
    elif which == "crypto":
        refs: Dict[str, object] = {}
        for k, fn in (("ma50_trend", ma50_replay), ("bayes_band", bayes_band_replay)):
            try:
                refs[k] = fn()
            except Exception as e:
                refs[k] = f"not computed: {type(e).__name__}: {str(e)[:120]}"
        out["development"]["correlation"] = correlations(dev["_blend_series"], refs)
    dv = passes_dev(dev)
    out["development_bar"] = dv
    b = dev["blend"]
    print(f"{NAME}[{which}] development {m.dev[0]}..{m.dev[1]} (record {dev['record'][0]}..{dev['record'][1]}): Sharpe {b['sharpe']}, "
          f"late {dev['late_sharpe']}, double cost {dev['double_cost_sharpe']}, control {dev['control']['mean']} sd {dev['control']['sd']}, "
          f"maxDD {b['max_dd']}, trades (median cell) {dev['trades_median_cell']} -> {'PASSES' if dv['pass'] else 'FAILS'} "
          f"{json.dumps(dv['conditions'])}", flush=True)
    if open_holdout:
        if not dv["pass"]:
            out["holdout_status"] = "refused: development did not pass, so the holdout stays locked and is not recorded as opened"
        else:
            from .validation.holdout import open_once
            open_once(f"{NAME}_{which}", opened if opened is not None else OPENED, __file__)
            _, h_hi = full.rows(*m.hold)
            hp = full.head(h_hi)
            hold = measure(hp, *m.hold, draws=draws, trials=trials)
            hv = passes_holdout(hold)
            out["holdout"], out["holdout_bar"], out["holdout_status"] = _clean(hold), hv, "opened"
            print(f"{NAME}[{which}] HOLDOUT {m.hold[0]}..{m.hold[1]} (opened once): Sharpe {hold['blend']['sharpe']}, late {hold['late_sharpe']}, "
                  f"double {hold['double_cost_sharpe']} -> {'SURVIVES' if hv['pass'] else 'FAILS'}", flush=True)
    out["status"] = "development run"
    out["verdict"] = ("PASS" if out.get("holdout_bar", {}).get("pass") else "FAILS HOLDOUT") if "holdout_bar" in out else (
        "PASSES DEVELOPMENT" if dv["pass"] else "FAIL")
    return out


def run(books: Sequence[str] = ("crypto", "etf", "mt5"), open_holdout: bool = False, reports: Path = REPORTS, draws: int = CONTROL_DRAWS) -> dict:
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    res = {"study": NAME, "registration": REGISTRATION, "ran": now.isoformat(timespec="seconds"), "paper_shadow_only": PAPER_SHADOW_ONLY,
           "rule": {"roc": ROC_N, "peak": PEAK_N, "ma": MA_N, "slope": SLOPE_N, "atr": ATR_N, "sigma_ref": round(SIGMA_REF, 6), "stop_roc": STOP_ROC,
                    "max_hold": MAX_HOLD, "grid": [c.key for c in GRID], "target_vol": TARGET_VOL, "cov_n": COV_N, "cap": CAP,
                    "gross_max": GROSS_MAX, "draws": draws}, "books": {}}
    for b in books:
        try:
            res["books"][b] = run_market(b, open_holdout, reports, draws)
        except FileNotFoundError as e:
            res["books"][b] = {"status": f"refused: {e}"}
            print(f"{NAME}[{b}]: refused: {e}", flush=True)
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / f"{NAME}.json"
    path.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {path}", flush=True)
    return res


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "proof"])
    ap.add_argument("--book", choices=["crypto", "etf", "mt5", "all"], default="all")
    ap.add_argument("--open-holdout", action="store_true")
    ap.add_argument("--root", default=None, help="the APEX checkout whose data/ and reports/ to use (the PC's main checkout)")
    ap.add_argument("--draws", type=int, default=CONTROL_DRAWS)
    a = ap.parse_args(argv)
    if a.root:
        os.chdir(a.root)
    books = ("crypto", "etf", "mt5") if a.book == "all" else (a.book,)
    if a.cmd == "proof":
        p = load_crypto()
        lo, hi = p.rows(*CRYPTO.dev)
        print(json.dumps(causality_proof(p.head(hi), lo + (hi - lo) // 2), indent=1))
        return 0
    run(books, a.open_holdout, draws=a.draws)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
