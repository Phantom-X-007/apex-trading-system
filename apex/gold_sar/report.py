"""Tables for docs/research/gold_sar/TABLES.md, written from reports/gold_sar/*.json (python -m apex.gold_sar.report).

Also writes docs/research/gold_sar/selection.json (each cell's frozen plateau setting) and mt5/sets/*.set (the EA's inputs for the video default, the
parity sample and each MT5 cell's selection). Research only.
"""
from __future__ import annotations

import glob
import json
import math
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

from . import mt5io
from .params import SARParams

ROOT = Path(__file__).resolve().parents[2]
REPORTS = ROOT / "reports" / "gold_sar"
OUT = ROOT / "docs" / "research" / "gold_sar"
ORDER = ["mt5_mqdemo_xauusd", "bnum_xauusdt", "whatif_xauusdt_ecn_fee", "bnum_paxgusdt", "bnspot_paxgusdt", "mt5_mqdemo_xagusd", "mt5_mqdemo_xptusd",
         "mt5_mqdemo_eurusd", "mt5_mqdemo_gbpusd", "mt5_mqdemo_us500", "mt5_mqdemo_ustec", "mt5_mqdemo_us30", "bnum_xagusdt", "bnum_xptusdt",
         "bnum_clusdt", "bnum_natgasusdt", "bnum_qqqusdt", "bnum_spyusdt", "bnum_btcusdt", "bnum_ethusdt", "bnum_solusdt", "bnum_hypeusdt"]


def _f(x, nd=0):
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, (int, np.integer)):
        return f"{int(x):,}"
    return f"{x:,.{nd}f}"


def _md(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for _, r in df.iterrows():
        lines.append("| " + " | ".join(str(r[c]) for c in cols) + " |")
    return "\n".join(lines)


def load_dev() -> Dict[str, Dict]:
    out = {}
    for f in glob.glob(str(REPORTS / "*_dev.json")):
        d = json.loads(Path(f).read_text())
        out[d["cell"]["name"]] = d
    return out


def main_table(dev: Dict[str, Dict]) -> str:
    rows = []
    for name in [c for c in ORDER if c in dev] + sorted(set(dev) - set(ORDER)):
        d = dev[name]
        b, sp, st = d["base"], d["selected_params"], d["stress"]
        g = pd.DataFrame(d["grid"])
        mid0 = None
        rows.append({
            "cell": name, "days": d["days"], "k": _f(d["k"], 3), "fee": d["venue"]["name"],
            "selected (init/trail/gap/start, mode, session)": f"{sp['init_stop']:g}/{sp['trail_dist']:g}/{sp['rev_gap']:g}/{sp['trail_start']:g}, "
                                                             f"{sp['trail_mode']}, {sp['sessions']}",
            "trades": _f(b["trades"]), "gross mid-to-mid $": _f(b.get("gross_mid")), "spread+slip $": _f(b.get("spread_slip_cost")),
            "fees $": _f(b.get("fees")), "net $": _f(b["net"]), "Sharpe": _f(b["sharpe"], 2), "best of 216": _f(g.sharpe.max(), 2),
            "net>0 of 216": int((g.net > 0).sum()), "WF OOS Sharpe": _f(d["wf_oos_sharpe"], 2), "PBO": _f(d["pbo"].get("pbo"), 2),
            "DSR": _f(b.get("dsr"), 2), "net at 50 ms fill $": _f(st["fill_latency_50ms"]["net"]), "dev bar": "pass" if d["dev_pass"] else "fail",
        })
    return _md(pd.DataFrame(rows))


def section4(d: Dict) -> str:
    b, st = d["base"], d["stress"]
    rows = [
        ("trades / flips an hour / median hold (s)", f"{_f(b['trades'])} / {_f(b.get('flips_per_hour'), 2)} / {_f(b.get('median_hold_s'), 1)}"),
        ("win rate / average win / average loss / payoff", f"{_f(100 * b.get('win_rate', 0), 1)} % / ${_f(b.get('avg_win'), 2)} / ${_f(b.get('avg_loss'), 2)} / "
                                                           f"{_f(b.get('payoff'), 2)}"),
        ("gross mid-to-mid / spread and slippage / fees / net", f"${_f(b.get('gross_mid'))} / ${_f(b.get('spread_slip_cost'))} / ${_f(b.get('fees'))} / "
                                                                f"${_f(b['net'])}"),
        ("costs as a share of gross (absolute mid-to-mid)", f"{_f(100 * b.get('cost_share_of_gross', float('nan')), 0)} %"),
        ("stop slippage vs the trigger: entry mean / SL exit mean / SL exit p95", f"{_f(b.get('stop_slip_entry_mean'), 3)} / {_f(b.get('stop_slip_exit_mean'), 3)} / "
                                                                                  f"{_f(b.get('stop_slip_exit_p95'), 3)}"),
        ("median spread at entry", _f(b.get("spread_entry_median"), 3)),
        ("Sharpe / max drawdown ($, share of $10k)", f"{_f(b['sharpe'], 2)} / ${_f(b['max_dd'])} ({_f(100 * b['max_dd_pct_capital'], 0)} %)"),
        ("top-10-day share of profit / net minus the 10 best days", f"{_f(b.get('top10_share'), 2)} / ${_f(b.get('total_minus_top10'))}"),
        ("double costs (fees x2, +half spread a fill)", f"${_f(st['double_cost']['net'])}"),
        ("+1 tick on every stop fill", f"${_f(st['plus_one_tick']['net'])}"),
        ("no spread filter / spread filter at 40 %", f"${_f(st['no_spread_filter']['net'])} / ${_f(st['tight_spread_filter']['net'])}"),
        ("the other session setting", f"${_f(st['other_session']['net'])}"),
        ("250 ms modify latency", f"${_f(st['latency_250ms']['net'])}"),
        ("fill latency 1 / 10 / 50 / 250 ms (net)", " / ".join(f"${_f(st[f'fill_latency_{x}ms']['net'])}" for x in (1, 10, 50, 250))),
        ("no fee at 0 ms / no fee at 50 ms", f"${_f(st['gross_no_fee']['net'])} / ${_f(st['gross_latency_50ms']['net'])}"),
    ]
    if "swap_cost_total" in b:
        rows.append(("swap (broker's figures) / net after swap", f"${_f(b['swap_cost_total'])} / ${_f(b['net_after_swap'])}"))
    if "net_before_2025_12" in b:
        rows.append(("net before / from Dec 2025 (tick-density change)", f"${_f(b['net_before_2025_12'])} / ${_f(b['net_from_2025_12'])}"))
    c = d["controls"]
    rows += [
        ("C1 random first entry: mean (sd), beaten by 2 sd?", f"${_f(c['c1_random_first_entry']['mean'])} ({_f(c['c1_random_first_entry']['sd'])}), "
                                                              f"{_f(c['c1_random_first_entry']['beats_by_2sd'])}"),
        ("C2 no reversal: total (bootstrap sd), beaten?", f"${_f(c['c2_no_reversal']['mean'])} ({_f(c['c2_no_reversal']['sd'])}), {_f(c['c2_no_reversal']['beats_by_2sd'])}"),
        ("C3 time-matched random: mean (sd), trades, beaten?", f"${_f(c['c3_time_matched_random']['mean'])} ({_f(c['c3_time_matched_random']['sd'])}), "
                                                               f"{_f(c['c3_time_matched_random'].get('trades_mean'))}, {_f(c['c3_time_matched_random']['beats_by_2sd'])}"),
        ("development bar items", ", ".join(f"{k}: {'ok' if v else 'FAIL'}" for k, v in d["dev_bar"].items())),
    ]
    return _md(pd.DataFrame(rows, columns=["item", "value"]))


def group_table(d: Dict, key: str) -> str:
    g = pd.DataFrame(d[key])
    if g.empty:
        return "(no trades)"
    first = g.columns[0]
    for c in ("net", "gross_mid", "costs", "avg_win", "avg_loss"):
        if c in g:
            g[c] = g[c].map(lambda x: _f(x))
    if "win_rate" in g:
        g["win_rate"] = g["win_rate"].map(lambda x: _f(100 * x, 1) + " %")
    if "payoff" in g:
        g["payoff"] = g["payoff"].map(lambda x: _f(x, 2))
    if "trades" in g:
        g["trades"] = g["trades"].map(lambda x: _f(int(x)))
    return _md(g.rename(columns={first: key.replace("by_", "")}))


def hl_table() -> str:
    rows = []
    for f in sorted(glob.glob(str(REPORTS / "hl_*.json"))):
        d = json.loads(Path(f).read_text())
        r = d["results"]
        rows.append({"coin": d["coin"], "feed": d["kind"], "setting from": d["label"], "from": d["first"][:16], "to": d["last"][:16], "days": d["days"],
                     "fee": f"{d['venue']['name']} ({d['venue']['taker_bp']} bp)", "median spread": _f(d["spread_median"], 4), "k": _f(d["k"], 3),
                     "trades": _f(r["base"]["trades"]), "net $": _f(r["base"]["net"]), "no fee $": _f(r["gross_no_fee"]["net"]),
                     "double cost $": _f(r["double_cost"]["net"]), "no fee, 50 ms fill $": _f(r.get("gross_latency_50ms", {}).get("net"))})
    return _md(pd.DataFrame(rows)) if rows else "(not run)"


def write_selection(dev: Dict[str, Dict]) -> Dict:
    sel = {}
    for name, d in dev.items():
        p = d["selected_params"]
        sel[name] = {"params": p, "selected_index": d["selected"], "dev_pass": d["dev_pass"], "dev_sharpe": d["base"]["sharpe"],
                     "frozen_from": f"{d['first_day']}..{d['last_day']}"}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "selection.json").write_text(json.dumps(sel, indent=1, sort_keys=True))
    return sel


def write_sets(sel: Dict) -> None:
    sets = ROOT / "mt5" / "sets"
    v = SARParams()
    mt5io.write_set(sets / "GoldSAR_video_default.set", mt5io.set_values(v, 0.10), header="gold_sar: the brief's reading of the video (XAUUSD, 0.1 lot)")
    mt5io.write_set(sets / "GoldSAR_parity.set", mt5io.set_values(v, 0.10, dump_ticks=True), header="gold_sar parity sample: video default + tick dump")
    for name, s in sel.items():
        if not name.startswith("mt5_"):
            continue
        p = SARParams(**{k: v for k, v in s["params"].items() if k in SARParams.__dataclass_fields__})
        lots = round(p.qty / (100.0 if "xau" in name else 1.0), 2) if "xau" in name else None
        if lots is None:
            continue                                         # other MT5 symbols: lots depend on the contract size; see the report
        mt5io.write_set(sets / f"GoldSAR_{name}.set", mt5io.set_values(p, lots, server_clock="eet"),
                        header=f"gold_sar {name}: plateau setting from development ({s['frozen_from']}); dev bar {'pass' if s['dev_pass'] else 'FAIL'}")


def combined(dev: Dict[str, Dict]) -> Dict:
    """Descriptive combined book (addendum 3): every pass-eligible cell's selected setting, $10,000 each, daily P&L summed on the union of days."""
    from .stats import CAPITAL, max_drawdown, sharpe
    cols = {n: pd.Series({int(k): v for k, v in d.get("base_daily", {}).items()}) for n, d in dev.items() if d["cell"]["pass_eligible"] and d.get("base_daily")}
    if not cols:
        return {}
    df = pd.DataFrame(cols).sort_index().fillna(0.0)
    tot = df.sum(axis=1)
    corr = df.corr().where(~np.eye(len(df.columns), dtype=bool)).stack()
    out = {"cells": list(df.columns), "days": int(len(df)), "capital": CAPITAL * len(df.columns), "net": float(tot.sum()),
           "sharpe_365": sharpe(tot, 365), "max_dd": max_drawdown(tot), "max_dd_share_of_capital": max_drawdown(tot) / (CAPITAL * len(df.columns)),
           "mean_pairwise_corr": float(corr.mean()) if len(corr) else float("nan"), "cells_net_positive": int((df.sum() > 0).sum())}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "combined.json").write_text(json.dumps(out, indent=1))
    return out


def main(argv=None) -> int:
    dev = load_dev()
    combined(dev)
    sel = write_selection(dev)
    write_sets(sel)
    parts = ["# gold_sar tables (generated by `python -m apex.gold_sar.report`; do not edit by hand)", "",
             "Development data only. No holdout was opened: no cell passed the development bar. Money is USD on the cell's size (10 oz for gold, "
             "about $40,000 notional otherwise); allocated capital $10,000 a cell.", "", "## Every cell, development", "", main_table(dev), ""]
    for name in [c for c in ORDER if c in dev]:
        d = dev[name]
        parts += [f"## {name}: section 4 tables (selected setting)", "", f"{d['first_day']} to {d['last_day']}, {d['days']} quoted days, "
                  f"{_f(d['n_ticks'])} quote updates, tick {d['tick']}, size {d['qty']:g} units, fee model `{d['venue']['name']}` ({d['venue']['source']}).", "",
                  section4(d), "", "By session (entry hour, UTC):", "", group_table(d, "by_session"), "", "By month (exit):", "", group_table(d, "by_month"), ""]
    parts += ["## Hyperliquid, descriptive (holdout window, read after every holdout decision)", "", hl_table(), ""]
    comb = REPORTS / "combined.json"
    if comb.exists():
        c = json.loads(comb.read_text())
        parts += ["## Combined book (descriptive)", "", "```", json.dumps(c, indent=1), "```", ""]
    (OUT / "TABLES.md").write_text("\n".join(parts), encoding="utf-8")
    print(f"wrote {OUT / 'TABLES.md'} ({len(dev)} cells)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
