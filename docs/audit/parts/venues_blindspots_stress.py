# Audit workstream V (docs/audit/parts/venues_blindspots.md, section 10.1). Run from the repo root on a copy with state/:
#   python docs/audit/parts/venues_blindspots_stress.py
# Apply docs/audit/pending_fixes/V05.md first, or edge_reversal_30d on the testnet book reads a runaway loss (finding V05).
"""Synthetic 2022-style stress of today's stack_core books (section 10.1 of the full audit). Research only: reads the read-only state
snapshot to build the book exactly as apex.stress_committee does, then replays SYNTHETIC paths (round numbers fixed before any run)."""
import json, math, sys
import numpy as np, pandas as pd
import os; sys.path.insert(0, os.environ.get("APEX_SRC", "."))
from apex import stress_committee as sc

inp = sc.book_inputs()
specs = sc.books(inp["mainnet_builder"])
liq = sc.Liquidity()

def daily(total, n):            # a move spread evenly in log over n days
    return math.expm1(math.log1p(total) / n)

def crash_paths(book, dispersion=False, fade_against=False):
    w = book["weights"]; carry = book["parts"]["carry"]
    coins = sorted(w)
    steps = 40
    def path(c):
        k = sc.kind(c)
        if k == "builder":
            r = np.zeros(steps)
            if fade_against:      # the weekend legs lose 1 % a day against their side
                r[:] = -np.sign(w[c]) * 0.01
            else:                  # equities fall with crypto, half as far
                r[0:10] = daily(-0.10, 10); r[10] = -0.05; r[20:22] = daily(-0.08, 2)
            return r
        maj = k == "major"
        r = np.zeros(steps)
        r[0:10] = daily(-0.20 if maj else -0.30, 10)       # slide
        r[10] = -0.15 if maj else -0.30                   # a LUNA-type day, one gap
        r[11:20] = daily(0.09 if maj else 0.18, 9)         # relief rally
        r[20:22] = daily(-0.20 if maj else -0.35, 2)       # an FTX-type two days
        r[22:40] = daily(-0.09 if maj else -0.15, 18)      # bleed
        if dispersion and carry.get(c, 0.0) < 0:           # the crowded shorts squeeze in the relief rally while longs keep falling
            r[11:13] = daily(0.40, 2)
        if dispersion and carry.get(c, 0.0) > 0:
            r[11:20] = daily(-0.10, 9)
        return r
    ret = pd.DataFrame({c: path(c) for c in coins}, index=range(steps))
    def fund(c):              # per 24 h step, paid by a long: crypto-wide flip negative in the crashes, positive in the rally
        if sc.kind(c) == "builder":
            return np.zeros(steps)
        f = np.zeros(steps)
        f[0:11] = -0.0002 * 24; f[11:20] = 0.0001 * 24; f[20:23] = -0.0005 * 24; f[23:40] = -0.0001 * 24
        return f
    fd = pd.DataFrame({c: fund(c) for c in coins}, index=range(steps))
    gap = np.zeros(steps, bool); gap[10] = True; gap[20] = True
    return ret, fd, gap

def flip_wide(book, rate=0.0005, days=7):
    coins = sorted(book["weights"]); steps = days * 24
    ret = pd.DataFrame({c: np.zeros(steps) for c in coins})
    fd = pd.DataFrame({c: (np.full(steps, -rate) if sc.kind(c) != "builder" else np.zeros(steps)) for c in coins})
    return ret, fd

def all_against(book, per_day=0.01, fund_h=0.0002, days=30):
    w = book["weights"]; coins = sorted(w)
    ret = pd.DataFrame({c: np.full(days, -np.sign(w[c]) * per_day) for c in coins})
    fd = pd.DataFrame({c: (np.full(days, np.sign(w[c]) * fund_h * 24) if sc.kind(c) != "builder" else np.zeros(days)) for c in coins})
    return ret, fd

out = {}
for name, spec in specs.items():
    book = sc.build_book(spec, inp)
    rows = {}
    shocks = []
    r, f, g = crash_paths(book)
    shocks.append(sc.Shock("crash2022_daily", "40 days: slide, LUNA day, rally, FTX days, bleed; funding flips negative crypto-wide", r, f, step_hours=24, gap=g))
    r, f, g = crash_paths(book, dispersion=True)
    shocks.append(sc.Shock("crash2022_dispersion", "as above, and the carry shorts squeeze +40 % in two days of the rally while the longs fall 10 %", r, f, step_hours=24, gap=g))
    r, f, g = crash_paths(book, dispersion=True, fade_against=True)
    shocks.append(sc.Shock("crash2022_all_correlated", "dispersion crash with the weekend legs also losing 1 % a day", r, f, step_hours=24, gap=g, with_fade=True))
    r, f = flip_wide(book)
    shocks.append(sc.Shock("funding_flip_wide_7d", "every crypto coin's funding -0.05 %/h for 7 days (shorts pay), prices flat", r, f, stress=sc.STRESS["normal"]))
    r, f = all_against(book)
    shocks.append(sc.Shock("edge_reversal_30d", "every leg moves 1 % a day against its side and pays 0.02 %/h funding, 30 days (the edge has died)", r, f, step_hours=24, with_fade=True))
    for s in shocks:
        for exch in (False, True):
            rows[f"{s.name}|{'stops' if exch else 'no stops'}"] = sc.simulate_shock(book, spec, s, liq, exch, inp["modes"])
    out[name] = rows

for name, rows in out.items():
    print("==", name)
    for k, v in rows.items():
        print(f"{k:40s} loss {v['loss']:+.3f} worst {v['worst']:.3f} pc_stop {v['pc_stop']} exch {v['exch_stops']}/{v['stops_unfilled']} fstops {v['funding_stops']} iso {v['iso_liquidated']} liq {v['account_liquidated']} left {v['flatten_left']} slip {v['slippage_pct']}")
