"""Tries to break weekend_fade. Nothing here changes a rule: these are checks on dates already seen."""
import numpy as np
import pandas as pd
from apex import hl_xyz as x
from apex.backtest.metrics import sharpe

HOUR = x.HOUR
d = x.load()
C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
P, H = d["P"], d["H"]
med, vol = x.median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
slip = x.slip_bp(med)
fee = x.fee_bp(d["growth"], C.columns)
rows = []
for s in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN"):
    ref, entry, exit_ = s - 28 * HOUR, s + 16 * HOUR, s + 24 * HOUR
    fri = s - pd.Timedelta(days=2)
    if not all(t in C.index for t in (ref, entry, exit_)) or fri not in med.index:
        continue
    move = np.log(C.loc[entry] / C.loc[ref])
    known = med.loc[fri].reindex(C.columns).ge(x.MIN_USD) & vol.loc[fri].reindex(C.columns).gt(0) & C.loc[entry].notna() & C.loc[exit_].notna()
    allm = known[known].index
    names = (known & move.abs().ge(x.FADE_MIN_MOVE))
    names = names[names].index
    if not len(allm):
        continue
    raw_all = C.loc[exit_, allm] / C.loc[entry, allm] - 1
    wall = 1 / vol.loc[fri, allm]
    wall = wall / wall.sum()
    row = {"mon": s + pd.Timedelta(days=1), "eligible": len(allm), "drift_all": float((wall * raw_all).sum()), "n": len(names)}
    if len(names):
        side = -np.sign(move[names])
        w = 1 / vol.loc[fri, names]
        w = w / w.sum()
        cost = (fee[names] * 2 + slip.loc[fri, names] * 3) * 1e-4
        fund = x._held_funding(H, entry + 4 * HOUR, exit_ + 4 * HOUR).reindex(names).fillna(0.0)
        raw = C.loc[exit_, names] / C.loc[entry, names] - 1
        ret = side * raw - side * fund - cost
        row.update(net=float((w * ret).sum()), long_w=float(w[side > 0].sum()), long_pnl=float((w * ret)[side > 0].sum()), short_pnl=float((w * ret)[side < 0].sum()),
                   drift_same=float((w * raw).sum()), cost=float((w * cost).sum()))
        for c in names:
            rows.append({"mon": row["mon"], "coin": c, "w": w[c], "pnl": w[c] * ret[c], "move": move[c], "usd_bar": np.nan})
    else:
        row.update(net=0.0, long_w=0.0, long_pnl=0.0, short_pnl=0.0, drift_same=0.0, cost=0.0)
    rows.append(row)
wk = pd.DataFrame([r for r in rows if "eligible" in r]).set_index("mon")
leg = pd.DataFrame([r for r in rows if "coin" in r])
check = x.weekend_fade(d)[0]
print("matches the registered book:", np.allclose(wk["net"].reindex(check[check != 0].index), check[check != 0]))
pd.set_option("display.width", 220)
print(wk.round(4).to_string())


def t(s):
    s = s.dropna()
    return s.mean() / s.std() * np.sqrt(len(s)), len(s)


dev, hold = wk[(wk["n"] > 0) & (wk.index <= x.DEV_END)], wk[(wk["n"] > 0) & (wk.index >= x.HOLD_START)]
for lab, g in (("dev", dev), ("holdout", hold), ("all", pd.concat([dev, hold]))):
    print(f"\n{lab}: weekends {len(g)} mean net {g['net'].mean():+.3%} t {t(g['net'])[0]:.2f} hit {(g['net'] > 0).mean():.0%} legs {int(g['n'].sum())}")
    print(f"  long share of weights {g['long_w'].mean():.0%}; pnl from longs {g['long_pnl'].sum():+.2%}, from shorts {g['short_pnl'].sum():+.2%}")
    print(f"  same 8 hours always long: all eligible {g['drift_all'].mean():+.3%} a weekend (t {t(g['drift_all'])[0]:.2f}), the traded names {g['drift_same'].mean():+.3%}")
    print(f"  cost per weekend {g['cost'].mean():.3%}")
    s = g["net"].sort_values(ascending=False)
    print(f"  total {(1 + g['net']).prod() - 1:+.2%}; without best 3 {(1 + s.iloc[3:]).prod() - 1:+.2%}; correlation of net with always-long drift {g['net'].corr(g['drift_all']):.2f}")
for lab, g in (("dev", leg[leg["mon"] <= x.DEV_END]), ("holdout", leg[leg["mon"] >= x.HOLD_START])):
    by = g.groupby("coin")["pnl"].sum().sort_values()
    print(f"\n{lab} markets {len(by)}; best {by.tail(6).round(4).to_dict()}; worst {by.head(4).round(4).to_dict()}")
    print(f"  top 5 share of total {by.tail(5).sum() / by.sum():.0%}; markets positive {(by > 0).mean():.0%}")
    big = g["move"].abs() >= 0.03
    print(f"  move >= 3%: legs {int(big.sum())}, pnl {g[big]['pnl'].sum():+.2%}; move 1-3%: legs {int((~big).sum())}, pnl {g[~big]['pnl'].sum():+.2%}")
