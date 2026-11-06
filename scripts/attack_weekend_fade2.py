"""Second round on weekend_fade. Is the entry price real, does the result depend on the exact hour, and how much can it hold? Checks only: no rule changes."""
from pathlib import Path

import numpy as np
import pandas as pd
from apex import hl_xyz as x
from apex.hl_data import _candles

HOUR = x.HOUR
d = x.load()
names = [c for c in d["H4"].columns if c.startswith("xyz:")]
C = d["H4"][names]
O = pd.DataFrame({c: pd.read_parquet(x._file(c, "h4"))["o"] for c in names}).reindex(C.index)
V = pd.DataFrame({c: pd.read_parquet(x._file(c, "h4"))["v"] * pd.read_parquet(x._file(c, "h4"))["c"] for c in names}).reindex(C.index)
P, H = d["P"], d["H"]
med, vol = x.median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
slip = x.slip_bp(med)
fee = x.fee_bp(d["growth"], C.columns)
SUNDAYS = pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN")


def book(px_in, px_out, sig_at=None):
    """px_in and px_out take (sunday, names) and give prices. The signal is always Saturday 00:00 to Sunday sig_at."""
    out = {}
    for s in SUNDAYS:
        ref, info, last = s - 28 * HOUR, s + (sig_at if sig_at is not None else 16) * HOUR, s + 24 * HOUR
        fri = s - pd.Timedelta(days=2)
        if not all(t in C.index for t in (ref, info, last)) or fri not in med.index:
            continue
        move = np.log(C.loc[info] / C.loc[ref])
        known = med.loc[fri].reindex(names).ge(x.MIN_USD) & vol.loc[fri].reindex(names).gt(0)
        go = known & move.abs().ge(x.FADE_MIN_MOVE)
        ns = go[go].index
        if not len(ns):
            continue
        a, b = px_in(s, ns), px_out(s, ns)
        ok = a.notna() & b.notna()
        ns = ns[ok]
        if not len(ns):
            continue
        w = 1 / vol.loc[fri, ns]
        w = w / w.sum()
        cost = (fee[ns] * 2 + slip.loc[fri, ns] * 3) * 1e-4
        out[s + pd.Timedelta(days=1)] = float((w * (-np.sign(move[ns]) * (b[ns] / a[ns] - 1) - cost)).sum())
    return pd.Series(out).sort_index()


def show(lab, r):
    r = r[r != 0]
    a, h = r[:x.DEV_END], r[x.HOLD_START:]
    t = lambda g: g.mean() / g.std() * np.sqrt(len(g)) if len(g) > 2 and g.std() > 0 else float("nan")
    print(f"{lab:46s} dev {a.mean():+.3%} t {t(a):5.2f} ({len(a)})   holdout {h.mean():+.3%} t {t(h):5.2f} ({len(h)})   all {r.mean():+.3%} t {t(r):5.2f}", flush=True)


close_in = lambda s, n: C.loc[s + 16 * HOUR, n]
close_out = lambda s, n: C.loc[s + 24 * HOUR, n]
show("as registered (funding left out here)", book(close_in, close_out))
show("first trade after the signal (bar open)", book(lambda s, n: O.loc[s + 20 * HOUR, n], close_out))
show("signal a bar old, same entry", book(close_in, close_out, 12))
show("signal a bar old, first trade after 20:00", book(lambda s, n: O.loc[s + 20 * HOUR, n], close_out, 12))
show("exit at first trade after Mon 04:00", book(close_in, lambda s, n: O.loc[s + 28 * HOUR, n]))
show("exit Mon 08:00", book(close_in, lambda s, n: C.loc[s + 28 * HOUR, n]))
show("exit Mon 12:00", book(close_in, lambda s, n: C.loc[s + 32 * HOUR, n]))
show("exit Mon 00:00, before US stocks reopen", book(close_in, lambda s, n: C.loc[s + 20 * HOUR, n]))
show("enter Sun 16:00, signal to 16:00", book(lambda s, n: C.loc[s + 12 * HOUR, n], close_out, 12))
show("enter Sat 20:00, signal to Sat 20:00: no reopen near", book(lambda s, n: C.loc[s - 8 * HOUR, n], lambda s, n: C.loc[s + 12 * HOUR, n], -8))

# Where in the hours does it come from? Each stretch, with no cost, on the registered names and sides
parts = {}
for s in SUNDAYS:
    ref, entry, last = s - 28 * HOUR, s + 16 * HOUR, s + 32 * HOUR
    fri = s - pd.Timedelta(days=2)
    if not all(t in C.index for t in (ref, entry, last)) or fri not in med.index:
        continue
    move = np.log(C.loc[entry] / C.loc[ref])
    go = med.loc[fri].reindex(names).ge(x.MIN_USD) & vol.loc[fri].reindex(names).gt(0) & move.abs().ge(x.FADE_MIN_MOVE) & C.loc[entry].notna() & C.loc[s + 24 * HOUR].notna()
    ns = go[go].index
    if not len(ns):
        continue
    w = 1 / vol.loc[fri, ns]
    w = w / w.sum()
    parts[s] = {f"{(a * HOUR + s).strftime('%a %H')}-{(b * HOUR + s).strftime('%a %H')}": float((w * -np.sign(move[ns]) * (C.loc[s + (b - 4) * HOUR, ns] / C.loc[s + (a - 4) * HOUR, ns] - 1)).sum()) for a, b in ((20, 24), (24, 28), (28, 32), (32, 36))}
print("\nmean gross by stretch, UTC")
print(pd.DataFrame(parts).T.mean().map(lambda v: f"{v:+.3%}").to_string())

# Capacity: our share of the volume actually traded in the entry bar and the exit bar
rows = []
for s in SUNDAYS:
    ref, entry, last = s - 28 * HOUR, s + 16 * HOUR, s + 24 * HOUR
    fri = s - pd.Timedelta(days=2)
    if s < pd.Timestamp(x.HOLD_START) or not all(t in C.index for t in (ref, entry, last)) or fri not in med.index:
        continue
    move = np.log(C.loc[entry] / C.loc[ref])
    go = med.loc[fri].reindex(names).ge(x.MIN_USD) & vol.loc[fri].reindex(names).gt(0) & move.abs().ge(x.FADE_MIN_MOVE) & C.loc[entry].notna() & C.loc[last].notna()
    ns = go[go].index
    if not len(ns):
        continue
    w = 1 / vol.loc[fri, ns]
    w = w / w.sum()
    for c in ns:
        rows.append({"s": s, "c": c, "w": w[c], "vol_in": V.at[s + 16 * HOUR, c], "vol_out": V.at[s + 24 * HOUR, c]})
t = pd.DataFrame(rows)
print(f"\nholdout legs {len(t)}: entry-bar volume, median ${t['vol_in'].median():,.0f}, 10th percentile ${t['vol_in'].quantile(.1):,.0f}; Monday exit bar median ${t['vol_out'].median():,.0f}")
for size in (10_000, 100_000, 1_000_000):
    share = (t["w"] * size) / t["vol_in"].clip(lower=1)
    wshare = float((share * t["w"]).sum() / t["w"].sum())
    print(f"  book ${size:>9,}: median leg ${(t['w'] * size).median():>9,.0f}, share of the entry bar's volume median {share.median():.2%}, weighted {wshare:.2%}, legs above 10 % of the bar {(share > .1).mean():.0%}")
