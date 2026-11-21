"""Trial clusters 79 to 84: more sleeves for the stack. Rules are in docs/HL_EDGE.md section 13, committed before any of this ran.

python -m apex.hl_more run                     development only, every sleeve
python -m apex.hl_more run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import RISK_UNIT, eligible, load_universe
from .hl_edge import _show, balanced, report
from .hl_multi import DEV_END, DEV_SHARPE, DEV_START, HOLD_END, HOLD_SHARPE, HOLD_START, _net, _sized, by_year
from .positioning import load_metrics

BTC, ETH = "BTCUSDT", "ETHUSDT"
OPENED = Path("reports/hl_more_holdouts_opened.txt")
ETF_ROOT = "data/etf_live"
ETF_NAMES = ("SPY", "QQQ")
ETF_DEV = ("2007-01-03", "2018-12-31")
ETF_HOLD = ("2019-01-01", "2026-09-30")
ETF_SIDE_BP = 10.0                  # builder market standard taker 9 bp, slippage 1 bp. Growth mode would be far lower and is the deployer's to withdraw
ETF_FUNDING = 0.10                  # a year on notional held. Measured so far: -0.9 % SP500, +5.5 % XYZ100, and the ETF closes include dividends the perp does not pay
ETF_SLEEVE = 0.5                    # of capital per ETF, so 1x when both are held
DIP_RSI, DIP_TREND, DIP_EXIT, DIP_MAX_HOLD = 10.0, 200, 5, 10
SPIKE = 0.002                       # a day's summed funding, about 73 % a year
SPIKE_TOP, SPIKE_HOLD, SPIKE_RISK = 100, 3, 0.1 * RISK_UNIT
BETA_DAYS = 90
FLUSH_SIGMA, FLUSH_DAYS, FLUSH_HOLD = 2.5, 3, 5
FLUSH_MIN_EVENTS = 10
GAP_MEAN, GAP_Z = 7, 90
TOP = 50
CONTROL_RUNS = 30


# --------------------------------------------------------------------------------------- cluster 79 and 80: index sleeves
def load_etfs(root: str = ETF_ROOT, names=ETF_NAMES) -> pd.DataFrame:
    out = {}
    for n in names:
        d = pd.read_csv(Path(root) / f"{n}_D1.csv", parse_dates=["time"]).set_index("time")
        out[n] = d["close"]
    return pd.concat(out, axis=1).dropna().sort_index()


def tom_weights(C: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    """Position at each close. It earns the last session of a month and the first three of the next, four sessions in all."""
    month = pd.Series(C.index.to_period("M"), index=C.index)
    first = month.groupby(month).cumcount() + 1
    last = month.groupby(month).cumcount(ascending=False) + 1
    earn = (first <= 3) | ((last == 1) & (month != month.iloc[-1]))     # the final month in the file has no known last session
    on = earn.shift(-1, fill_value=False)
    w = pd.DataFrame({c: on.astype(float) * ETF_SLEEVE for c in C.columns}, index=C.index)
    return w.shift(delay).fillna(0.0)


def rsi2(c: pd.Series) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    down = (-d.clip(upper=0)).ewm(alpha=0.5, adjust=False).mean()
    return 100 - 100 / (1 + up / down.replace(0, np.nan))


def dip_weights(C: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    """Each ETF on its own: buy the close when RSI(2) < 10 above the 200-day average. Out when the close is over the 5-day average, or after 10 sessions."""
    w = pd.DataFrame(0.0, index=C.index, columns=C.columns)
    for col in C:
        c = C[col]
        rsi, trend, fast = rsi2(c).to_numpy(), c.rolling(DIP_TREND).mean().to_numpy(), c.rolling(DIP_EXIT).mean().to_numpy()
        v, held = c.to_numpy(), 0
        out = np.zeros(len(c))
        for i in range(len(c)):
            if held:
                if v[i] > fast[i] or held >= DIP_MAX_HOLD:
                    held = 0                                            # an exit and an entry never share a close
                else:
                    held += 1
            elif rsi[i] < DIP_RSI and v[i] > trend[i]:
                held = 1
            out[i] = ETF_SLEEVE if held else 0.0
        w[col] = out
    return w.shift(delay).fillna(0.0)


def etf_book(w: pd.DataFrame, C: pd.DataFrame, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(w.abs())
    days = pd.Series(C.index, index=C.index).diff().dt.days.fillna(1.0)
    funding = held.abs().sum(axis=1) * ETF_FUNDING * cost_mult * days / 365
    net = (held * C.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - funding - (change * ETF_SIDE_BP * 1e-4 * cost_mult).sum(axis=1)
    return net, int((change > 0).sum().sum())


def random_spells(w: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """The control for a long sleeve: the same spells, the same lengths, on random dates, so it earns the market's drift for the same time in the market."""
    out = pd.DataFrame(0.0, index=w.index, columns=w.columns)
    for col in w:
        on = (w[col] != 0).to_numpy()
        size = float(w[col].abs().max()) if on.any() else 0.0
        starts = np.flatnonzero(on & ~np.r_[False, on[:-1]])
        ends = np.flatnonzero(on & ~np.r_[on[1:], False])
        x = np.zeros(len(on))
        for length in ends - starts + 1:
            at = int(rng.integers(0, max(len(on) - length, 1)))
            x[at:at + length] = size
        out[col] = x
    return out


# --------------------------------------------------------------------------------------- cluster 81: funding_spike
def spike_sides(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, btc: str = BTC) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """-1 on a day's funding at or above SPIKE, +1 at or below -SPIKE, for coins among the most liquid. BTC is the hedge and never a signal."""
    elig = eligible(P, Q, SPIKE_TOP)[0].copy()
    if btc in elig:
        elig[btc] = False
    return (-1.0 * (F >= SPIKE) + 1.0 * (F <= -SPIKE)).where(elig, 0.0).fillna(0.0), elig


def random_sides(sides: pd.DataFrame, elig: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """The control: each day's same number of shorts and longs, on coins drawn at random from the eligible ones."""
    out = np.zeros(sides.shape)
    e, s = elig.to_numpy(), sides.to_numpy()
    for t in np.flatnonzero((s != 0).any(axis=1)):
        pool = np.flatnonzero(e[t])
        k = int((s[t] != 0).sum())
        if len(pool) < k:
            continue
        pick = rng.choice(pool, k, replace=False)
        out[t, pick] = s[t][s[t] != 0]
    return pd.DataFrame(out, index=sides.index, columns=sides.columns)


def spike_weights(sides: pd.DataFrame, P: pd.DataFrame, delay: int = 0, btc: str = BTC, hold: int = SPIKE_HOLD) -> pd.DataFrame:
    """Held for SPIKE_HOLD days from the signal's close. Each position has a fixed risk, the book caps at RISK_UNIT, BTC hedges the beta."""
    r = np.log(P).diff()
    dvol = r.rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    pos = sides.where(sides != 0).ffill(limit=hold - 1).fillna(0.0)
    w = (pos * SPIKE_RISK / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    risk = (w.abs() * dvol).sum(axis=1)
    w = w.mul((RISK_UNIT / risk.replace(0, np.nan)).clip(upper=1.0).fillna(1.0), axis=0)
    beta = r.rolling(BETA_DAYS, min_periods=60).cov(r[btc]).div(r[btc].rolling(BETA_DAYS, min_periods=60).var(), axis=0).clip(0.1, 3.0).fillna(1.0)
    w = w.where(P.shift(-1).notna(), 0.0)                               # no position into a day with no price, and so no hedge for it
    w[btc] = -(w * beta).sum(axis=1)
    return w.shift(delay).fillna(0.0)


# --------------------------------------------------------------------------------------- cluster 82: capitulation
def flush_events(P: pd.DataFrame, Q: pd.DataFrame) -> pd.Series:
    """The most liquid 50 fell, in three days, by at least 2.5 of their own usual three-day moves, measured before the fall."""
    m = P.pct_change(fill_method=None).where(eligible(P, Q, TOP)[0]).mean(axis=1)
    sd = m.rolling(60, min_periods=40).std().shift(FLUSH_DAYS)
    return m.rolling(FLUSH_DAYS).sum() <= -FLUSH_SIGMA * sd * np.sqrt(FLUSH_DAYS)


def flush_weights(events: pd.Series, P: pd.DataFrame, delay: int = 0, coins=(BTC, ETH)) -> pd.DataFrame:
    on = events.astype(float).where(events).ffill(limit=FLUSH_HOLD - 1).fillna(0.0)
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for c in coins:
        w[c] = on / len(coins)
    return w.shift(delay).fillna(0.0)


# --------------------------------------------------------------------------------------- cluster 83: alt_weekend
def weekend_signal(P: pd.DataFrame) -> pd.DataFrame:
    """Against Saturday and Sunday's move, on Sunday's row only. balanced() takes ranks, so removing the market's move would change nothing."""
    s = -(np.log(P) - np.log(P.shift(2)))
    return s.where(pd.Series(P.index.dayofweek == 6, index=P.index))


def weekend_weights(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    """On at Sunday's close, off at Monday's. One day a week, at full risk that day."""
    dvol = np.log(P).diff().rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    w = (balanced(sig.where(eligible(P, Q, TOP)[0])) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    w = w.where(P.shift(-1).notna(), 0.0)
    return w.shift(delay).fillna(0.0)


# --------------------------------------------------------------------------------------- cluster 84: smart_gap
def gap_signal(M: Dict[str, pd.DataFrame], index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """Top traders' long and short ratio over all accounts', each coin against its own past. load_metrics has already lagged it one hour."""
    gap = (np.log(M["ls_top_pos"]) - np.log(M["ls_all"])).resample("1D").last()
    mean = gap.rolling(GAP_MEAN, min_periods=5).mean()
    z = (mean - mean.rolling(GAP_Z, min_periods=60).mean()) / mean.rolling(GAP_Z, min_periods=60).std()
    z.columns = [f"{c}USDT" if not str(c).endswith("USDT") else c for c in z.columns]
    return z.reindex(index=index, columns=columns)


# --------------------------------------------------------------------------------------- the bar
def passes_neutral(base: float, late: float, double: float, control_mean: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and control_mean <= 0


def passes_long(base: float, late: float, double: float, control_mean: float, control_sd: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and base > control_mean + 2 * control_sd


def survives(base: float, late: float, double: float) -> bool:
    return base > HOLD_SHARPE and late > 0 and double > 0


def final_verdict(dev_ok: bool, holdout) -> str:
    """A study's one-word result after development and, if opened, its holdout or locked forward reading (a dict with "passes"; a dict with
    only "refused" was not read). Audit 2026-11-21 (S08): the line each study had written its own way printed "PASSES DEVELOPMENT" after
    a holdout that had been opened and failed (statarb_band, 2026-11-21), so a failed study read as a promising one."""
    if not dev_ok:
        return "FAIL"
    if isinstance(holdout, dict) and "passes" in holdout:
        return "PASS" if holdout["passes"] else "FAILS HOLDOUT"
    return "PASSES DEVELOPMENT"


def _controls(fn: Callable[[np.random.Generator], pd.Series], start: str, end: str, periods: int, seed: int, runs: int = CONTROL_RUNS) -> Tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    x = [sharpe(fn(rng)[start:end], periods) for _ in range(runs)]
    return float(np.mean(x)), float(np.std(x)), float(np.max(x))


class Sleeve:
    """book(delay, cost_mult) gives the net daily record and trade count. control(rng) gives one control's record."""

    def __init__(self, name: str, book: Callable, control: Callable, dev: Tuple[str, str], hold: Tuple[str, str], periods: int, long_side: bool, seed: int):
        self.name, self.book, self.control, self.dev, self.hold, self.periods, self.long_side, self.seed = name, book, control, dev, hold, periods, long_side, seed

    def judge(self) -> bool:
        s, e = self.dev
        r, n = self.book(0, 1.0)
        base, late, double = sharpe(r[s:e], self.periods), sharpe(self.book(1, 1.0)[0][s:e], self.periods), sharpe(self.book(0, 2.0)[0][s:e], self.periods)
        mean, sd, best = _controls(self.control, s, e, self.periods, self.seed)
        ok = passes_long(base, late, double, mean, sd) if self.long_side else passes_neutral(base, late, double, mean)
        _show(f"{self.name} dev", report(r[s:e], n, self.periods))
        print(f"{'':26s} late SR {late:.2f}, double cost SR {double:.2f}, control mean {mean:.2f} sd {sd:.2f} best {best:.2f}, by year {by_year(r[s:e])}. {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
        return ok

    def open_holdout(self) -> bool:
        s, e = self.hold
        r, n = self.book(0, 1.0)
        base, late, double = sharpe(r[s:e], self.periods), sharpe(self.book(1, 1.0)[0][s:e], self.periods), sharpe(self.book(0, 2.0)[0][s:e], self.periods)
        ok = survives(base, late, double)
        _show(f"{self.name} HOLDOUT", report(r[s:e], n, self.periods))
        print(f"{'':26s} late SR {late:.2f}, double cost SR {double:.2f}, by year {by_year(r[s:e])}, total {(1 + r[s:e]).prod() - 1:+.2%}. {'SURVIVES' if ok else 'fails its holdout'}", flush=True)
        return ok


def sleeves() -> Dict[str, Sleeve]:
    C = load_etfs()
    P, Q, F = load_universe()
    sides, elig = spike_sides(P, Q, F)
    events = flush_events(P, Q)
    wsig = weekend_signal(P)
    hourly = pd.date_range(P.index[0], P.index[-1] + pd.Timedelta(hours=23), freq="h")
    gap = gap_signal(load_metrics(hourly), P.index, P.columns)
    etf_dev, etf_hold = ETF_DEV, ETF_HOLD
    dev, hold = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
    tom, dip = tom_weights(C), dip_weights(C)

    def noise(rng, mask):
        return pd.DataFrame(rng.standard_normal(P.shape), index=P.index, columns=P.columns).where(mask)

    return {
        "tom": Sleeve("tom", lambda d, c: etf_book(tom_weights(C, d), C, c), lambda g: etf_book(random_spells(tom, g), C)[0], etf_dev, etf_hold, 252, True, 79),
        "index_dip": Sleeve("index_dip", lambda d, c: etf_book(dip_weights(C, d), C, c), lambda g: etf_book(random_spells(dip, g), C)[0], etf_dev, etf_hold, 252, True, 80),
        "funding_spike": Sleeve("funding_spike", lambda d, c: _net(spike_weights(sides, P, d), P, Q, F, c), lambda g: _net(spike_weights(random_sides(sides, elig, g), P), P, Q, F)[0], dev, hold, 365, False, 81),
        "capitulation": Sleeve("capitulation", lambda d, c: _net(flush_weights(events, P, d), P, Q, F, c), lambda g: _net(random_spells(flush_weights(events, P), g), P, Q, F)[0], dev, hold, 365, True, 82),
        "alt_weekend": Sleeve("alt_weekend", lambda d, c: _net(weekend_weights(wsig, P, Q, d), P, Q, F, c), lambda g: _net(weekend_weights(noise(g, _sunday_mask(P)), P, Q), P, Q, F)[0], dev, hold, 365, False, 83),
        "smart_gap": Sleeve("smart_gap", lambda d, c: _sized(gap, P, Q, F, delay=d, cost_mult=c), lambda g: _sized(noise(g, gap.notna()), P, Q, F)[0], dev, hold, 365, False, 84),
    }


def _sunday_mask(P: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(np.repeat((P.index.dayofweek == 6).reshape(-1, 1), P.shape[1], axis=1), index=P.index, columns=P.columns)


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None) -> Dict[str, bool]:
    all_ = sleeves()
    out = {}
    for name, s in all_.items():
        if open_holdout and name != open_holdout:
            continue
        out[name] = s.judge()
    if open_holdout:
        if not out.get(open_holdout):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        _note_opened(open_holdout)
        all_[open_holdout].open_holdout()
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    x = a.parse_args()
    run(x.open_holdout)
