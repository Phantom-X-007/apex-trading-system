"""Cluster 98: the formulaic factor libraries of HKUDS/Vibe-Trading on the Binance perp universe (docs/HL_EDGE.md section 98, registered
before any of it ran).

python -m apex.factor_zoo                     development only (2022-03 to 2024-12): every eligible formula, the random-signal control,
                                               and which pass; writes reports/factor_zoo.json
python -m apex.factor_zoo --open-holdout ID   opens 2025-01 to 2026-09 once, for a formula that passed development

The formulas (apex/vendor/vibe_zoo, MIT; Kakushadze's 101, Guotai Junan's 191, Qlib's Alpha158, academic proxies) were written for
equities. Each one is read as a cross-sectional signal: long the top third, short the bottom third of the 50 most traded perps, the
same count each side, inverse-volatility, rebalanced every `decay_horizon` days the formula's own metadata declares (at least 1, at most
20), costs and funding as cluster 57 (apex/hl_multi.py), the book at 10 % volatility. A formula needing a sector, fundamentals or any
input this data lacks is skipped and listed. Every formula counts as one trial: the deflated Sharpe uses the firm's count plus all of
them, so a library of 400 formulas has to clear a far higher bar than one idea would.

Reads data/universe_ohlcv (apex/data/perp_ohlcv.py) and data/universe (funding). Sends nothing.
"""
from __future__ import annotations

import argparse
import ast
import importlib
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible
from .hl_edge import FIRM_TRIALS, TARGET_VOL, balanced, report
from .hl_multi import DEV_END, DEV_SHARPE, DEV_START, HOLD_END, HOLD_SHARPE, HOLD_START, TOP, _net
from .portfolio import vol_target

ZOO = Path(__file__).parent / "vendor" / "vibe_zoo" / "zoo"
OHLCV = Path("data/universe_ohlcv")
FUNDING = Path("data/universe")
REPORT = Path("reports/factor_zoo.json")
OPENED = Path("reports/factor_zoo_holdouts_opened.txt")
LIBRARIES = ("alpha101", "gtja191", "qlib158", "academic")
HAVE = {"open", "high", "low", "close", "volume", "amount", "vwap", "benchmark_close"}
ALLOWED_IMPORTS = {"__future__", "numpy", "pandas", "math", "apex.vendor.vibe_zoo.base", "apex.vendor.vibe_zoo._backend"}
MAX_HORIZON = 20
BTC = "BTCUSDT"
PLACEBO_N = 30


# ------------------------------------------------------------------------------------------------ the formulas
def imports_of(path: Path) -> set:
    t = ast.parse(Path(path).read_text(encoding="utf-8"))
    out = set()
    for n in ast.walk(t):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            out.add(n.module or "")
    return out


def catalogue(zoo: Path = ZOO, libraries=LIBRARIES) -> Tuple[Dict[str, dict], Dict[str, str]]:
    """{id: {"module", "meta"}} for every formula this data can feed, and {id or file: why skipped}. A file importing anything but
    numpy, pandas, math and the vendored operators is refused before it is imported: downloaded code runs only after that check."""
    ok, skipped = {}, {}
    for lib in libraries:
        for p in sorted((zoo / lib).glob("*.py")):
            if p.name.startswith("_"):
                continue
            bad = imports_of(p) - ALLOWED_IMPORTS
            if bad:
                skipped[f"{lib}/{p.stem}"] = f"imports {sorted(bad)}"
                continue
            mod = importlib.import_module(f"apex.vendor.vibe_zoo.zoo.{lib}.{p.stem}")
            meta = getattr(mod, "__alpha_meta__", None)
            if not isinstance(meta, dict) or not callable(getattr(mod, "compute", None)):
                skipped[f"{lib}/{p.stem}"] = "no metadata or compute()"
                continue
            fid = str(meta.get("id") or f"{lib}_{p.stem}")
            need = set(meta.get("columns_required") or [])
            if meta.get("requires_sector"):
                skipped[fid] = "needs a sector"
            elif meta.get("extras_required"):
                skipped[fid] = f"needs {meta['extras_required']}"
            elif not need <= HAVE:
                skipped[fid] = f"needs {sorted(need - HAVE)}"
            else:
                ok[fid] = {"module": mod.__name__, "meta": meta}
    return ok, skipped


def horizon(meta: dict) -> int:
    try:
        h = int(meta.get("decay_horizon") or 1)
    except (TypeError, ValueError):
        h = 1
    return max(1, min(MAX_HORIZON, h))


# ------------------------------------------------------------------------------------------------ the data
def load_panel(ohlcv: Path = OHLCV, funding: Path = FUNDING, start: str = "2022-01-01") -> Tuple[dict, pd.DataFrame, pd.DataFrame]:
    """The panel the formulas read (one column per perp), the quote-volume frame for eligibility and costs, and daily funding."""
    cols: Dict[str, Dict[str, pd.Series]] = {c: {} for c in ("open", "high", "low", "close", "volume", "qvol")}
    for p in Path(ohlcv).glob("*.parquet"):
        d = pd.read_parquet(p)
        if len(d) < 30:
            continue
        for c in cols:
            cols[c][p.stem] = d[c].astype(float)
    if not cols["close"]:
        raise SystemExit(f"no daily bars in {ohlcv}: run python -m apex.data.perp_ohlcv first")
    wide = {c: pd.concat(v, axis=1).sort_index() for c, v in cols.items()}
    idx = wide["close"].index[wide["close"].index >= start]
    wide = {c: v.reindex(idx) for c, v in wide.items()}
    F = {}
    for s in wide["close"].columns:
        f = Path(funding) / f"{s}.parquet"
        if f.exists():
            F[s] = pd.read_parquet(f)["funding"]
    F = pd.concat(F, axis=1).reindex(index=idx, columns=wide["close"].columns) if F else pd.DataFrame(np.nan, index=idx, columns=wide["close"].columns)
    vol = wide["volume"].where(wide["volume"] > 0)
    panel = {"open": wide["open"], "high": wide["high"], "low": wide["low"], "close": wide["close"], "volume": wide["volume"],
             "amount": wide["qvol"], "vwap": (wide["qvol"] / vol).where(lambda x: np.isfinite(x)),
             "benchmark_close": pd.DataFrame({c: wide["close"][BTC] for c in wide["close"].columns}) if BTC in wide["close"] else None}
    if panel["benchmark_close"] is None:
        panel.pop("benchmark_close")
    return panel, wide["qvol"], F


# ------------------------------------------------------------------------------------------------ the book
def weights(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, every: int, delay: int = 0, top: int = TOP) -> pd.DataFrame:
    """Cluster 57's book (hl_multi.weights), rebalanced every `every` days instead of on Mondays. Position at a day's close, earning from
    the next day on."""
    elig, _ = eligible(P, Q, top)
    dvol = np.log(P).diff().rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    s = sig.replace([np.inf, -np.inf], np.nan)
    w = (balanced(s.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * 0.01
    on = pd.Series(np.arange(len(P)) % every == 0, index=P.index)
    w = w.where(on, np.nan).ffill().fillna(0.0)
    w = w.shift(delay).fillna(0.0)
    return w.where(P.shift(-1).notna(), 0.0)


def sized(sig, P, Q, F, every: int, start, end, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    raw, n = _net(weights(sig, P, Q, every, delay), P, Q, F, cost_mult)
    return vol_target(raw, TARGET_VOL, 365)[start:end], n


def placebo(P, Q, F, every: int, n: int = PLACEBO_N, seed: int = 98) -> float:
    rng = np.random.default_rng(seed)
    return float(np.mean([sharpe(sized(pd.DataFrame(rng.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()),
                                         P, Q, F, every, DEV_START, DEV_END)[0], 365) for _ in range(n)]))


def passes_dev(rep: dict, late: float, double: float, control: float) -> bool:
    """Cluster 57's rule plus the deflated Sharpe at the whole library's count (report()'s gates)."""
    return rep["sharpe"] > DEV_SHARPE and late > 0 and double > 0 and control <= 0 and rep["pass"]


def run(open_holdout: Optional[str] = None, limit: Optional[int] = None) -> dict:
    cat, skipped = catalogue()
    ids = sorted(cat)[:limit] if limit else sorted(cat)
    panel, Q, F = load_panel()
    P = panel["close"]
    trials = FIRM_TRIALS + len(ids)
    controls = {h: placebo(P, Q, F, h) for h in sorted({horizon(cat[i]["meta"]) for i in ids})}
    rows, errors = [], {}
    for fid in ids:
        meta, every = cat[fid]["meta"], horizon(cat[fid]["meta"])
        try:
            with np.errstate(all="ignore"):
                sig = importlib.import_module(cat[fid]["module"]).compute({k: v.copy() for k, v in panel.items()})
            sig = sig.reindex(index=P.index, columns=P.columns).astype(float)
        except Exception as e:                                 # one formula's fault is recorded, the rest go on
            errors[fid] = f"{type(e).__name__}: {str(e)[:120]}"
            continue
        r, n = sized(sig, P, Q, F, every, DEV_START, DEV_END)
        if len(r.dropna()) < 200:
            errors[fid] = "under 200 days of returns"
            continue
        rep = report(r, n, trials=trials)
        late = sharpe(sized(sig, P, Q, F, every, DEV_START, DEV_END, delay=1)[0], 365)
        double = sharpe(sized(sig, P, Q, F, every, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
        rows.append({"id": fid, "every": every, "sharpe": rep["sharpe"], "dsr": rep["dsr"], "psr": rep["psr"], "max_dd": rep["max_dd"],
                     "late": late, "double": double, "control": controls[every], "trades": n,
                     "passes": passes_dev(rep, late, double, controls[every]), "formula": meta.get("formula_latex", "")})
    out = {"trials_counted": trials, "formulas": len(ids), "skipped": skipped, "errors": errors, "controls": controls,
           "rows": sorted(rows, key=lambda x: -x["sharpe"]), "passed": [r["id"] for r in rows if r["passes"]]}
    if open_holdout:
        if open_holdout not in out["passed"]:
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        prior = OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split()
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        sig = importlib.import_module(cat[open_holdout]["module"]).compute({k: v.copy() for k, v in panel.items()}).reindex_like(P)
        every = horizon(cat[open_holdout]["meta"])
        r, n = sized(sig, P, Q, F, every, HOLD_START, HOLD_END)
        late = sharpe(sized(sig, P, Q, F, every, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(sized(sig, P, Q, F, every, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        sr = sharpe(r, 365)
        out["holdout"] = {"id": open_holdout, "sharpe": sr, "late": late, "double": double, "repeat": bool(prior),
                          "survives": sr > HOLD_SHARPE and late > 0 and double > 0}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--open-holdout")
    ap.add_argument("--limit", type=int)
    a = ap.parse_args(argv)
    out = run(a.open_holdout, a.limit)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"{out['formulas']} formulas, {len(out['skipped'])} skipped, {len(out['errors'])} errors; trials counted {out['trials_counted']}")
    print("random-signal control, development Sharpe by rebalance days:", {k: round(v, 2) for k, v in out["controls"].items()})
    for r in out["rows"][:15]:
        print(f"{r['id']:24s} every {r['every']:2d}d  SR {r['sharpe']:5.2f}  DSR {r['dsr']:.2f}  late {r['late']:5.2f}  double {r['double']:5.2f}"
              f"  {'PASSES development' if r['passes'] else 'fails'}")
    print("passed development:", out["passed"] or "none")
    if "holdout" in out:
        print("holdout:", out["holdout"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
