"""statarb_band: cluster 87's slow statarb with cluster 190's no-trade band, two cost cuts that each worked, never combined. Rules:
docs/pending/statarb_band.md.

python -m apex.statarb_band run                  development only (2022-03-01 to 2024-12-31)
python -m apex.statarb_band run --open-holdout   the locked period (2025-01-01 to 2026-09-30), once, and only if development passed

Why. pca_statarb (76) made Sharpe 1.21 before cost and 0.30 after, on 20,939 trades. Trading it a quarter of the way each day (statarb_slow,
87) lifted it to exactly 0.75, the bar, and not above it. The no-trade band (net_band, 190) passed on the netted book: a coin moves only when
it is more than 0.25 % of capital from its target, then all the way, so the many small daily trades that carry few dollars are skipped. Chosen
after seeing 87's near miss, and written as such in the registration.

Everything comes from the modules that ran 76, 87 and 190, unchanged: the s-score (hl_quant.s_scores, through hl_pool's cache, so the score is
the one 87 traded), the sides and the glide (hl_pool.statarb_slow: hl_quant.statarb_sides, statarb_weights, trade_slowly at 0.25), the band
(hl_turnover.band_path at BAND_NARROW, 0.25 %), and the costs and funding (hl_multi._net: 5 bp taker plus 2, 5 or 10 bp by rank, funding as paid).

The one joint. 87 is sized by scaling its daily return to 10 % volatility (portfolio.vol_target), so its positions in capital are its raw glide
weights times that day's scale. The band is in capital, so it is applied there: each close's capital target is the glide weight times the
scale vol_target sets for the next day (read from vol_target's own output, and known at that close: it uses the record through it), and the
banded book is charged as it trades, re-sizing included. 87 recomputed the same way, glide and no band, is reported beside it and must be beaten.

Nothing here sends an order, reads a key or writes anything a book reads. It writes reports/statarb_band_<time>.json only.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_pool as hp
from . import hl_quant as q
from .backtest.metrics import sharpe
from .broad import eligible, load_universe
from .hl_edge import TARGET_VOL, report
from .hl_more import final_verdict, passes_neutral, survives
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, TOP, _net
from .hl_turnover import BAND_NARROW, band_path
from .portfolio import vol_target
from .validation.holdout import open_once

NAME = "statarb_band"
BAND = BAND_NARROW                          # 0.25 % of capital, cluster 190
STATARB_SLOW_DEV = 0.75                     # cluster 87's recorded development Sharpe: the band must beat it
CONTROL_RUNS, CONTROL_SEED = hp.CONTROL_RUNS, 85      # as 87's control: 20 runs from one generator seeded 85
OPENED = Path("reports/statarb_band_holdouts_opened.txt")
REPORTS = Path("reports")


def scores(P: pd.DataFrame, Q: pd.DataFrame, root: Optional[Path] = None) -> pd.DataFrame:
    """Cluster 76's s-score, read from (or written to) hl_pool's cache, so it is the score 87 traded."""
    return hp._cached("s_scores", lambda: q.s_scores(P, eligible(P, Q, TOP)[0]), root or hp.CACHE).reindex(index=P.index, columns=P.columns)


def next_scale(raw: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """At each close, the scale vol_target applies to the next day's return: vol_target(raw) / raw one day on. vol_target's scale for day t+1
    uses the record through t, so it is known at t's close. A day the book was flat (raw exactly 0) keeps the last scale; nothing is held then."""
    scale = (vol_target(raw, TARGET_VOL, 365) / raw.where(raw != 0)).ffill().fillna(1.0)
    return scale.reindex(index).ffill().fillna(1.0).shift(-1).ffill().fillna(1.0)


def capital_weights(glide: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> pd.DataFrame:
    """87's positions as shares of capital: the glide weights times the next day's volatility scale of 87's own standard-cost record. The scale
    comes from the standard-cost record in every stress, so a stress changes the costs, never the size."""
    raw, _ = _net(glide, P, Q, F)
    return glide.mul(next_scale(raw, glide.index), axis=0)


def book(s: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, delay: int = 0, cost_mult: float = 1.0,
         rng: Optional[np.random.Generator] = None, banded: bool = True) -> Tuple[pd.Series, int, pd.DataFrame]:
    """(daily net return, trades, positions held). banded=False is 87 on the same accounting: glide and scale, no band."""
    W = capital_weights(hp.statarb_slow(s, P, delay=delay, rng=rng), P, Q, F)
    w = band_path(W, BAND) if banded else W
    r, n = _net(w, P, Q, F, cost_mult)
    return r, n, w


def recorded_87(s: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> pd.Series:
    """Cluster 87 exactly as it was scored (hl_pool's _sized_w), to check the base reproduces its 0.75."""
    return hp._sized_w(hp.statarb_slow(s, P), P, Q, F)[0]


def _sr(r: pd.Series, a: str, b: str) -> float:
    return float(sharpe(r[a:b], 365))


def trades_in(w: pd.DataFrame, a: str, b: str) -> int:
    """Position changes of the book `w` inside a..b only, counted as hl_multi._net counts them (a coin's weight changing on a day). `_net` counts
    the whole panel, so a period report that used its count showed the same number for development and holdout (audit S20)."""
    return int((w.diff().abs().fillna(0.0)[a:b] > 0).sum().sum())


def judge(s, P, Q, F, a: str, b: str, controls: int = CONTROL_RUNS) -> dict:
    """Every number is read on a..b. `controls` random-side draws are run for ANY period this is called for, development or holdout, and the
    result says how many ran (`controls_run`) so a report whose controls never ran (audit S20: the holdout was once judged with 0) cannot pass
    for one whose controls did. A control that never ran is NaN, not 0.0: 0.0 satisfies the neutral bar's `control_mean <= 0`, so the zero-run
    default read as a clean control (the second half of S20, closed in Wave 40-G); NaN fails every bar that reads it."""
    if controls < 0:
        raise ValueError(f"controls must be >= 0, got {controls}")
    r, n_all, w = book(s, P, Q, F)
    n = trades_in(w, a, b)
    base, late = _sr(r, a, b), _sr(book(s, P, Q, F, delay=1)[0], a, b)
    double, free = _sr(book(s, P, Q, F, cost_mult=2.0)[0], a, b), _sr(book(s, P, Q, F, cost_mult=0.0)[0], a, b)
    glide = book(s, P, Q, F, banded=False)
    rng = np.random.default_rng(CONTROL_SEED)
    sims = [_sr(book(s, P, Q, F, rng=rng)[0], a, b) for _ in range(controls)]
    traded = w.diff().abs().fillna(0.0)[a:b].sum(axis=1).mean() * 365
    traded_glide = glide[2].diff().abs().fillna(0.0)[a:b].sum(axis=1).mean() * 365
    rep = report(r[a:b].dropna(), n) if len(r[a:b].dropna()) > 2 else {}
    return {"sharpe": base, "late": late, "double_cost": double, "before_cost": free, "trades": n, "trades_whole_sample": int(n_all),
            "controls_run": len(sims), "control_seed": CONTROL_SEED,
            "control_mean": float(np.mean(sims)) if sims else float("nan"), "control_sd": float(np.std(sims)) if sims else float("nan"),
            "control_best": float(np.max(sims)) if sims else float("nan"), "glide_no_band_sharpe": _sr(glide[0], a, b),
            "recorded_87_sharpe": _sr(recorded_87(s, P, Q, F), a, b), "traded_x_a_year": float(traded), "traded_glide_x_a_year": float(traded_glide),
            "max_dd": float(rep.get("max_dd", np.nan)), "mc95_dd": float(rep.get("mc95_dd", np.nan))}


def controls_read(m: dict) -> bool:
    """A period's random-side control produced a number: `control_mean` is finite. A zero-run period carries NaN (judge), a legacy report
    carries its 0.0 default, which is told apart by `legacy_controls_never_ran`; a bar never reads a control that did not run."""
    v = m.get("control_mean")
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def passes_dev(m: dict) -> bool:
    """87's neutral bar (above 0.75, late and double cost positive, random-side control mean at or below zero), above 87's recorded 0.75, and
    above 87 recomputed on the same accounting (glide, no band) and as recorded, on the same dates. Fails closed when no control was read."""
    return (controls_read(m) and passes_neutral(m["sharpe"], m["late"], m["double_cost"], m["control_mean"]) and m["sharpe"] > STATARB_SLOW_DEV
            and m["sharpe"] > m["glide_no_band_sharpe"] and m["sharpe"] > m["recorded_87_sharpe"])


def passes_hold(m: dict) -> bool:
    """87's holdout bar (above 0.5, late and double cost positive) and above the glide without the band on the same dates. The holdout's bar
    does not use the control's value, but a holdout judged with no control read is the S20 report that cannot be trusted: fails closed."""
    return controls_read(m) and survives(m["sharpe"], m["late"], m["double_cost"]) and m["sharpe"] > m["glide_no_band_sharpe"]


def legacy_controls_never_ran(period: object) -> bool:
    """True for a judged period of a report written before S20 was closed, whose controls never ran: it has a Sharpe but no `controls_run`
    (or 0). The 2026-11-21 holdout reading (Sharpe -2.33) is one: `controls_run` absent and `control_mean` 0.0 by default. Pure, read-only."""
    if not isinstance(period, dict) or "sharpe" not in period:
        return False
    run = period.get("controls_run")
    return run is None or (isinstance(run, int) and not isinstance(run, bool) and run < 1)


def audit_control_symmetry(out: dict) -> dict:
    """Pure. Whether every judged period of a report ran the same random-side controls: same count (at least one) and the same seed, on the
    development window and on the holdout alike. A period that was not judged (None, or a dict holding only `refused`) is not counted."""
    judged = {k: out[k] for k in ("development", "holdout") if isinstance(out.get(k), dict) and "sharpe" in out[k]}
    runs = {k: (0 if legacy_controls_never_ran(v) else int(v["controls_run"])) for k, v in judged.items()}
    seeds = {k: v.get("control_seed") for k, v in judged.items()}
    ok = bool(judged) and all(r >= 1 for r in runs.values()) and len(set(runs.values())) == 1 and len(set(seeds.values())) == 1
    return {"judged": sorted(judged), "controls_run": runs, "control_seeds": seeds, "symmetric": ok}


def _note_opened(name: str = NAME, path: Optional[Path] = None) -> None:
    open_once(name, Path(path) if path is not None else OPENED, __file__)


def _show(label: str, m: dict) -> None:
    print(f"{label:22s} SR {m['sharpe']:5.2f} (before costs {m['before_cost']:.2f}), late {m['late']:.2f}, double cost {m['double_cost']:.2f}, "
          f"random side mean {m['control_mean']:.2f} best {m['control_best']:.2f} ({m.get('controls_run', '?')} runs); glide without the band {m['glide_no_band_sharpe']:.2f}, "
          f"87 as recorded {m['recorded_87_sharpe']:.2f}; traded {m['traded_x_a_year']:.0f}x a year against {m['traded_glide_x_a_year']:.0f}x", flush=True)


def run(open_holdout: bool = False, loader: Optional[Callable] = None, scores_fn: Optional[Callable] = None, controls: int = CONTROL_RUNS,
        opened: Optional[Path] = None) -> dict:
    P, Q, F = (loader or load_universe)()
    s = (scores_fn or scores)(P, Q)
    dev = judge(s, P, Q, F, DEV_START, DEV_END, controls)
    ok = passes_dev(dev)
    _show(f"{NAME} dev", dev)
    print("PASSES development" if ok else "fails development: the holdout stays locked", flush=True)
    out: dict = {"study": NAME, "registered": "docs/pending/statarb_band.md (2026-11-20, before any run)", "band": BAND, "glide": hp.LAMBDA,
                 "development": {**dev, "dates": [DEV_START, DEV_END], "passes": ok}, "holdout": None}
    if open_holdout and not ok:
        out["holdout"] = {"refused": "development did not pass, so the holdout stays locked"}
        print("the holdout is opened only after a development pass, so it stays locked", flush=True)
    elif open_holdout:
        if controls < 1:       # the holdout is opened once; opening it with no control would burn it on a report that cannot be read (S20)
            raise ValueError("the holdout is opened once and needs its random-side controls: controls must be >= 1")
        _note_opened(path=opened)
        h = judge(s, P, Q, F, HOLD_START, HOLD_END, controls)
        hok = passes_hold(h)
        out["holdout"] = {**h, "dates": [HOLD_START, HOLD_END], "passes": hok}
        _show(f"{NAME} HOLDOUT", h)
        print("SURVIVES the holdout: a forward paper book beside the others may be registered" if hok else "fails its holdout", flush=True)
    hold = out["holdout"] if isinstance(out["holdout"], dict) else {}
    out["controls_run"] = {"development": dev.get("controls_run"), "holdout": hold.get("controls_run")}     # None: that period was not judged
    out["controls_symmetry"] = audit_control_symmetry(out)
    out["verdict"] = final_verdict(ok, out["holdout"])
    return out


def write_report(out: dict, root: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{out['study']}_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, choices=[NAME],
                    help="the research queue passes its reading name after it: 'statarb_band holdout statarb_band'")
    a = ap.parse_args(argv)
    out = run(open_holdout=bool(a.open_holdout))
    print(f"report: {write_report(out)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
