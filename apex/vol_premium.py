"""Short-volatility premium with a tail hedge, as a PROXY on Binance's BVOL index. Rules: docs/pending/vol_premium.md.

python -m apex.vol_premium run                  development only (2023-06-01 to 2025-06-30)
python -m apex.vol_premium run --open-holdout   the locked period (2025-07-01 to 2026-09-30), once, and only if development passed

THIS IS A PROXY, NOT REAL OPTION PRICES. There is no option chain in this repo and no Deribit account. Every option here is a Black-Scholes
value (zero rate, no dividends) at an implied volatility read from Binance's BVOL index (apex/data/bvol.py: the last reading of each UTC day,
BTC and ETH), settled on Binance's daily spot close. So the model prices every strike at one volatility: it has no skew, no term structure
(the index's own horizon is not 7 days and was not checked), no bid-ask beyond the fixed haircut below, and no margin. A real 10 % out-of-the-
money put costs more than this prices it (skew), and a real short straddle can be marked far against the seller between sale and expiry
(this record is realised at expiry only). A pass therefore justifies ONE thing: paying for Deribit option data and opening an account to run
the real test. It never justifies trading, sizing or wiring anything. Every output of this module says so.

The book: each day a seventh of the notional is sold as a 7-day at-the-money straddle priced at the day's BVOL, and a 10 % out-of-the-money put
is bought against it, on BTC and ETH half each. Each settles seven days later on the spot close (the seven weekday tranches follow hl_angles:
no day-of-week luck). The put covers the downside only: if spot rises sharply the short call is unhedged, and that loss is not capped here.
Notional equals capital (cash collateral, no leverage), so a return is a fraction of notional.

Nothing here sends an order, reads a key or writes anything a book reads. stdout only.
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .data.bvol import OUT as BVOL_DIR
from .hl_edge import report
from .venue_profiles import profile

OPENED = Path("reports/vol_premium_holdouts_opened.txt")
COINS = ("BTC", "ETH")
DEV = ("2023-06-01", "2025-06-30")             # the BVOL archive starts mid 2023 (apex/data/bvol.py)
HOLD = ("2025-07-01", "2026-09-30")
DAYS = 7                                       # the straddle's life, and the number of weekday tranches
PUT_OTM = 0.10                                 # the hedge's strike, below spot
VOL_DAYS = 30                                  # the control's realised-volatility window
# Fixed before any result. Assumptions, not measurements (see the module's docstring and the registration):
SELL_HAIRCUT_PTS = 1.0                         # vol points under BVOL at which the straddle is sold (half a spread)
BUY_HAIRCUT_PTS = 2.0                          # vol points over the put's volatility at which the hedge is bought (wider in the wings)
PUT_SKEW = 0.0                                 # the put's volatility as BVOL x (1 + this): the spec prices it at BVOL. The stress uses SKEW_STRESS
SKEW_STRESS = 0.25
FEE_CAP = 0.125                                # a leg's fee is at most this share of its price (Deribit's published rule, unverified: venue_profiles notes say to confirm)
DEV_SHARPE, HOLD_SHARPE = 1.0, 0.5             # higher than the venue-native books' 0.75: short-vol records look good until the tail arrives
MAX_MC95_DD = 0.25
T_BAR = 2.0
PROXY_NOTE = ("PROXY ONLY: Black-Scholes at BVOL, not real option prices. A pass justifies obtaining Deribit data and an account, never trading.")
# Which code prices the options. "proxy" (the default, and what the registration ran on) is the closed form below; "ql" calls QuantLib through
# apex/options_ql.py (pip install -r requirements-optional.txt), set by --pricer ql. Same model either way (Black-Scholes, zero rate, spot
# settled), so on complete data the two agree to 1e-10. They differ on a day with no BVOL: the proxy prices it at intrinsic, ql gives NaN.
PRICER = "proxy"
PRICERS = ("proxy", "ql")


# ------------------------------------------------------------------------------------------------ Black-Scholes, r = 0
_erf = np.vectorize(math.erf, otypes=[float])


def _ncdf(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + _erf(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def bs_call(S, K, sigma, T: float) -> np.ndarray:
    """Black-Scholes call, zero rate. sigma is a fraction a year, T in years. At sigma <= 0 it is the intrinsic value."""
    if PRICER == "ql":
        from .options_ql import bs_price_array
        return bs_price_array(S, K, sigma, T, "C")
    S, K, sig = (np.asarray(v, dtype=float) for v in (S, K, sigma))
    ok = sig > 0
    s = np.where(ok, sig, 1.0) * math.sqrt(T)
    d1 = (np.log(S / K) + 0.5 * s * s) / s
    d2 = d1 - s
    return np.where(ok, S * _ncdf(d1) - K * _ncdf(d2), np.maximum(S - K, 0.0))


def bs_put(S, K, sigma, T: float) -> np.ndarray:
    """By put-call parity at a zero rate: put = call - S + K. With PRICER "ql", QuantLib's put itself."""
    if PRICER == "ql":
        from .options_ql import bs_price_array
        return bs_price_array(S, K, sigma, T, "P")
    S, K = np.asarray(S, dtype=float), np.asarray(K, dtype=float)
    return bs_call(S, K, sigma, T) - S + K


def fee(price, S, cost_mult: float = 1.0) -> np.ndarray:
    """One leg's opening fee: the venue's taker bp on the underlying, at most FEE_CAP of the option's price."""
    return np.minimum(profile("deribit").taker_bp * 1e-4 * np.asarray(S, dtype=float), FEE_CAP * np.asarray(price, dtype=float)) * cost_mult


# ------------------------------------------------------------------------------------------------ one tranche
def week_returns(spot: pd.Series, iv: pd.Series, cost_mult: float = 1.0, skew: float = PUT_SKEW, stale: bool = False) -> pd.Series:
    """Per entry day: sell the 7-day at-the-money straddle at BVOL, buy the 10 % out-of-the-money put, settle on the spot close seven days on.
    The return is the net per unit of spot at entry (notional = the spot). cost_mult scales the haircuts and the fees. stale: price from the
    previous day's BVOL, the information-one-day-late stress. NaN where any input of that tranche is missing."""
    s = spot.astype(float).copy()
    s.index = pd.to_datetime(s.index).normalize()
    s = s[~s.index.duplicated()].asfreq("D")
    v = iv.astype(float).copy()
    v.index = pd.to_datetime(v.index).normalize()
    v = v[~v.index.duplicated()].reindex(s.index)
    if stale:
        v = v.shift(1)
    S0 = s.to_numpy()
    ST = s.shift(-DAYS).to_numpy()
    sig = v.to_numpy() / 100.0
    T = DAYS / 365.0
    sold = np.maximum(sig - SELL_HAIRCUT_PTS * cost_mult / 100.0, 1e-4)
    paid = np.maximum(sig * (1.0 + skew) + BUY_HAIRCUT_PTS * cost_mult / 100.0, 1e-4)
    K, Kp = S0, S0 * (1.0 - PUT_OTM)
    call, put_atm, put_otm = bs_call(S0, K, sold, T), bs_put(S0, K, sold, T), bs_put(S0, Kp, paid, T)
    premium = call + put_atm
    fees = fee(call, S0, cost_mult) + fee(put_atm, S0, cost_mult) + fee(put_otm, S0, cost_mult)
    payoff = np.abs(ST - K) - np.maximum(Kp - ST, 0.0)
    out = (premium - put_otm - payoff - fees) / S0
    return pd.Series(out, index=s.index)


def record(per_coin: Dict[str, pd.Series], coins: Tuple[str, ...] = COINS) -> Tuple[pd.Series, int]:
    """Daily net record as a fraction of notional. A tranche's result lands on its settlement day, a seventh of the notional each, the coins
    sharing it equally; a coin with no valid tranche that day is flat. Also the number of legs opened (three a tranche)."""
    parts, n = [], 0
    for c in coins:
        w = per_coin[c].copy()
        n += 3 * int(w.notna().sum())
        w.index = w.index + pd.Timedelta(days=DAYS)               # settled seven days after entry
        parts.append(w / DAYS / len(coins))
    r = pd.concat(parts, axis=1).sum(axis=1, min_count=1).dropna()
    return r, n


def realised(spot: pd.Series) -> pd.Series:
    """30-day realised volatility in percent a year, to each close: the control's price."""
    s = spot.astype(float).copy()
    s.index = pd.to_datetime(s.index).normalize()
    return np.log(s).diff().rolling(VOL_DAYS, min_periods=VOL_DAYS).std() * math.sqrt(365.0) * 100.0


def book(data: Dict[str, Dict[str, pd.Series]], cost_mult: float = 1.0, skew: float = PUT_SKEW, stale: bool = False, control: bool = False) -> Tuple[pd.Series, int]:
    """data[coin] = {"spot": daily close, "iv": BVOL}. control: the same trades priced at the trailing realised volatility instead of BVOL, what the
    same sale earns with no implied-volatility information; it must come out near cost, and the book must beat it."""
    per = {c: week_returns(d["spot"], realised(d["spot"]) if control else d["iv"], cost_mult, skew, stale) for c, d in data.items()}
    return record(per, tuple(data))


# ------------------------------------------------------------------------------------------------ the bar
def weekly(r: pd.Series) -> pd.Series:
    """Weekly sums: the daily record's tranches overlap for six days, so a t-statistic on days would be too large."""
    return r.resample("W").sum()


def t_stat(x: pd.Series) -> float:
    x = x.dropna()
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))) if len(x) > 2 and x.std(ddof=1) > 0 else 0.0


def passes_dev(base: float, double: float, skewed: float, stale: float, t_vs_control: float, mc95_dd: float) -> bool:
    return base > DEV_SHARPE and min(double, skewed, stale) > 0 and t_vs_control >= T_BAR and mc95_dd < MAX_MC95_DD


def survives(base: float, double: float, skewed: float, mc95_dd: float) -> bool:
    return base > HOLD_SHARPE and min(double, skewed) > 0 and mc95_dd < MAX_MC95_DD


def measure(data: Dict[str, Dict[str, pd.Series]], period: Tuple[str, str], holdout: bool = False) -> dict:
    s, e = period
    r, n = book(data)
    r = r[s:e]
    ctrl = book(data, control=True)[0][s:e]
    stress = {"double": book(data, cost_mult=2.0)[0][s:e], "skewed": book(data, skew=SKEW_STRESS)[0][s:e], "stale": book(data, stale=True)[0][s:e]}
    sh = {k: sharpe(v, 365) for k, v in stress.items()}
    both = pd.concat([r, ctrl], axis=1, keys=["a", "b"]).dropna()
    t = t_stat(weekly(both["a"] - both["b"]))
    rep = report(r, n, 365)
    wk = weekly(r)
    ok = survives(sharpe(r, 365), sh["double"], sh["skewed"], rep["mc95_dd"]) if holdout else passes_dev(sharpe(r, 365), sh["double"], sh["skewed"], sh["stale"], t, rep["mc95_dd"])
    return {"sharpe": sharpe(r, 365), "control_sharpe": sharpe(ctrl, 365), "t_vs_control": t, "stress": sh, "report": rep, "weeks": int(len(wk)),
            "worst_week": float(wk.min()), "best_week": float(wk.max()), "weeks_lost_over_5pct": int((wk < -0.05).sum()), "passes": ok}


def _note_opened(name: str = "vol_premium") -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def show(label: str, m: dict) -> None:
    rep = m["report"]
    print(f"{label:18s} SR {m['sharpe']:5.2f}  CAGR {rep['cagr']:6.1%}  DD {rep['max_dd']:5.1%}  MC95 DD {rep['mc95_dd']:5.1%}  trades {rep['trades']}  "
          f"worst week {m['worst_week']:6.1%}  best week {m['best_week']:6.1%}  weeks lost over 5 % {m['weeks_lost_over_5pct']} of {m['weeks']}", flush=True)
    print(f"{'':18s} control (priced at realised vol) SR {m['control_sharpe']:.2f}, book less control t {m['t_vs_control']:.2f}; "
          + ", ".join(f"{k} {v:.2f}" for k, v in m["stress"].items()), flush=True)


def load(bvol: Path = BVOL_DIR, spot: Optional[Callable[[], pd.DataFrame]] = None) -> Dict[str, Dict[str, pd.Series]]:
    """BVOL's daily last reading and Binance spot's daily close for each coin."""
    if spot is None:
        from .hl_cross import spot_panels
        S = spot_panels(list(COINS))[0]
    else:
        S = spot()
    out = {}
    for c in COINS:
        iv = pd.read_parquet(Path(bvol) / f"{c}.parquet")["iv"]
        out[c] = {"spot": S[c].dropna(), "iv": iv}
    return out


def main(argv: Optional[List[str]] = None, data: Optional[Dict[str, Dict[str, pd.Series]]] = None) -> int:
    global PRICER
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", "vol_premium"],
                    help="the research queue passes its reading name after it: 'vol_premium holdout vol_premium'")
    ap.add_argument("--pricer", choices=PRICERS, default="proxy", help="proxy (default): the closed form here; ql: QuantLib via apex/options_ql.py")
    a = ap.parse_args(argv)
    PRICER = a.pricer
    print(PROXY_NOTE + ("" if PRICER == "proxy" else f" Priced by {PRICER}."), flush=True)
    d = data if data is not None else load()
    m = measure(d, DEV)
    show("vol_premium dev", m)
    print("PASSES development as a proxy: " + PROXY_NOTE if m["passes"] else "fails development: the holdout stays locked", flush=True)
    if a.open_holdout and not m["passes"]:
        print("the holdout is opened only for a book that passed development, so it stays locked", flush=True)
    elif a.open_holdout:
        _note_opened()
        h = measure(d, HOLD, holdout=True)
        show("vol_premium HOLD", h)
        print(("SURVIVES the holdout as a proxy: " if h["passes"] else "fails the holdout. ") + PROXY_NOTE, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
