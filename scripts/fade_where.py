"""Where has weekend_fade's money come from? PYTHONPATH=. python scripts/fade_where.py. Same rule and cost as the book, split by leg. Reads only."""
import numpy as np
import pandas as pd

from apex import hl_xyz as x
from apex.data.cross import TRADFI

d = x.load()
C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
P, H = d["P"], d["H"]
med, vol = x.median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
slip, fee = x.slip_bp(med), x.fee_bp(d["growth"], C.columns, False)
HOUR = pd.Timedelta(hours=1)
shared = {f"xyz:{v}" for v in TRADFI.values()}
rows = []
for s in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN"):
    ref, entry, out, fri = s - 28 * HOUR, s + 16 * HOUR, s + 24 * HOUR, s - pd.Timedelta(days=2)
    if not all(t in C.index for t in (ref, entry, out)) or fri not in med.index:
        continue
    move = np.log(C.loc[entry] / C.loc[ref])
    go = med.loc[fri].reindex(C.columns).ge(x.MIN_USD) & vol.loc[fri].reindex(C.columns).gt(0) & C.loc[entry].notna() & C.loc[out].notna() & move.abs().ge(x.FADE_MIN_MOVE)
    if not go.any():
        continue
    names = go[go].index
    side = -np.sign(move[names])
    w = 1 / vol.loc[fri, names]
    w = w / w.sum()
    cost = (fee[names] * 2 + slip.loc[fri, names] * 3) * 1e-4
    fund = x._held_funding(H, entry + 4 * HOUR, out + 4 * HOUR).reindex(names).fillna(0.0)
    gross = side * (C.loc[out, names] / C.loc[entry, names] - 1)
    for c in names:
        rows.append(dict(week=s + pd.Timedelta(days=1), coin=c, w=w[c], gross=gross[c], net=gross[c] - side[c] * fund[c] - cost[c], cost=cost[c], move=move[c], long=side[c] > 0, usd=med.loc[fri, c], shared=c in shared, fee=fee[c]))
t = pd.DataFrame(rows)
t["pnl"] = t.w * t.net
wk = t.groupby("week").pnl.sum()
print(f"book check: {len(wk)} weekends, mean {wk.mean():+.3%}, total {(1 + wk).prod() - 1:+.2%}. Against the book {x.weekend_fade(d)[0].pipe(lambda r: r[r != 0]).mean():+.3%}")


def part(name, mask):
    g = t[mask]
    p = g.groupby("week").pnl.sum().reindex(wk.index).fillna(0)
    tt = p.mean() / (p.std() / np.sqrt(len(p))) if p.std() > 0 else 0
    print(f"  {name:38s} legs {len(g):5d}, share of book {g.w.sum() / t.w.sum():5.1%}, adds {p.mean():+.3%} a weekend (t {tt:5.2f}), mean leg net {g.net.mean():+.3%}, gross {g.gross.mean():+.3%}, cost {g.cost.mean():.3%}")


print("By whether Binance lists the market")
part("on Binance too", t.shared)
part("xyz only", ~t.shared)
print("By period")
for a, b in (("2025-10-01", "2026-01-25"), ("2026-01-26", "2026-05-31"), ("2026-06-01", "2026-11-30")):
    part(f"{a} to {b}", (t.week >= a) & (t.week <= b))
    part(f"   of which on Binance too", (t.week >= a) & (t.week <= b) & t.shared)
    part(f"   of which xyz only", (t.week >= a) & (t.week <= b) & ~t.shared)
print("By direction and size")
part("bought after a fall", t.long)
part("sold after a rise", ~t.long)
part("move 1 % to 3 %", t["move"].abs() < 0.03)
part("move 3 % to 6 %", (t["move"].abs() >= 0.03) & (t["move"].abs() < 0.06))
part("move over 6 %", t["move"].abs() >= 0.06)
print("By fee")
part("growth mode", t.fee < 1.0)
part("standard fee", t.fee >= 1.0)
print("Largest and smallest contributors, net sum weighted")
s = t.groupby("coin").pnl.sum().sort_values()
print(" worst", s.head(8).round(4).to_dict())
print(" best", s.tail(8).round(4).to_dict())
print(" share of total from the top 5 names", round(float(s.tail(5).sum() / s.sum()), 2), "| names", len(s))
print("Best weekends:", wk.sort_values().tail(5).round(4).to_dict())
print("Total without the best 3 weekends:", f"{(1 + wk.sort_values().iloc[:-3]).prod() - 1:+.2%}")
