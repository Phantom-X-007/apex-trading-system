"""The RD-Agent-style factor loop: a model proposes factors as formulas, the standard harness scores them on development data, the scores go back.

python -m apex.factor_loop                       development only: up to MAX_ROUNDS rounds of N factors; writes reports/factor_loop.json
python -m apex.factor_loop --open-holdout        opens 2025-01 to 2026-09 once, for the top factor that passed development, and for nothing else
python -m apex.factor_loop --print-brief         shows what round 1 would send and sends nothing

Why it looks like this (docs/pending/factor_loop.md). Microsoft's RD-Agent closes a loop: propose a factor, compute it, backtest it in one
fixed harness, feed the result back. Here the proposer is the idea mill's model (apex/idea_mill.py, abliteration.ai, key read by its _key()
and never printed or logged), the harness is cluster 266's (apex/factor_zoo.py: long the top third and short the bottom third of the 50 most
traded perps, costs and funding as cluster 57, the book at 10 % volatility, the random-signal control, the late and double-cost checks).

What the model can and cannot do:
- It writes formulas, never code. A formula is parsed with `ast` and checked against a node whitelist, a column whitelist and an operator
  whitelist before anything is computed, then evaluated by a small walker over those nodes. Nothing is eval'd or exec'd, so a reply holding
  an attribute access, a lambda, an import or a dunder name is rejected as text.
- The operators are the vendored operator set (apex/vendor/vibe_zoo/base.py, the one the alpha101 formulas call): ts_mean, ts_std, ts_rank,
  delta, rank, zscore and ts_corr (written `corr`), and numpy's log, abs and sign as those formulas use them. delta cannot look ahead (lag
  of at least 1). Division, addition, subtraction, multiplication and a minus sign are the only arithmetic.
- It sees formulas and development scores only: never a holdout figure, a position, a wallet or a key. A model that saw the holdout would be
  fitting it. The holdout is never read until --open-holdout, and then for one factor.

Every factor scored is a trial. A round is one cluster; its deflated Sharpe uses the firm's trial count plus every factor scored so far, this
round's and the earlier ones, because a round mutates the last one's best and the rounds are not independent. A Bonferroni test on the same
count is a second gate. The final verdict is recomputed at the final count, so a factor that looked good in round 1 is judged at the count
it earned after round 4.

READ-ONLY on data. Writes only reports/. Places no order, sizes nothing, and nothing reads its output as a signal.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import factor_zoo as Z
from .backtest.metrics import sharpe
from .hl_edge import FIRM_TRIALS, report
from .hl_multi import DEV_END, DEV_SHARPE, DEV_START, HOLD_END, HOLD_SHARPE, HOLD_START
from .vendor.vibe_zoo import base as B

REPORT = Path("reports/factor_loop.json")
OPENED = Path("reports/factor_loop_holdout_opened.txt")
MAX_ROUNDS = 4                  # a hard cap: the loop cannot be asked for more
MAX_PER_ROUND = 12
EVERY = 5                       # rebalance days for every factor: the model does not choose a horizon, as that would be one more thing to fit
PLACEBO_N = 30
ALPHA = 0.05                    # Bonferroni: a factor's one-sided p must be under ALPHA / (factors scored)
FEEDBACK_TOP, FEEDBACK_BOTTOM = 8, 3

# ------------------------------------------------------------------------------------------------ the language
COLUMNS = ("open", "high", "low", "close", "volume", "funding", "oi")     # oi only when the panel has it (daily Binance metrics, if cached)
MIN_WINDOW, MAX_WINDOW = 2, 60
MAX_CHARS, MAX_NODES, MAX_DEPTH = 240, 60, 9
# name: (argument kinds, implementation). "x" is a column-shaped frame, "n" an integer window written as a literal.
OPERATORS: Dict[str, Tuple[str, Callable]] = {
    "ts_mean": ("xn", B.ts_mean), "ts_std": ("xn", B.ts_std), "ts_rank": ("xn", B.ts_rank), "delta": ("xn", B.delta),
    "corr": ("xxn", B.ts_corr), "rank": ("x", B.rank), "zscore": ("x", B.zscore),
    "log": ("x", lambda x: np.log(x.where(x > 0))),        # a log of zero or less is missing, never minus infinity
    "abs": ("x", lambda x: x.abs()), "sign": ("x", np.sign),
}
_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Constant, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.USub, ast.UAdd)


class ExprError(ValueError):
    """Why a formula was refused. The text is shown to the model, so it holds no data."""


def _depth(n: ast.AST) -> int:
    return 1 + max((_depth(c) for c in ast.iter_child_nodes(n)), default=0)


def compile_expr(text: str, columns: Tuple[str, ...] = COLUMNS) -> ast.Expression:
    """The formula's tree, or ExprError. Nothing is computed here, and the whitelist is the whole of what can ever run."""
    if not isinstance(text, str) or not text.strip():
        raise ExprError("empty formula")
    if len(text) > MAX_CHARS:
        raise ExprError(f"longer than {MAX_CHARS} characters")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError:
        raise ExprError("not a valid expression") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES or _depth(tree) > MAX_DEPTH:
        raise ExprError("too large or too deep")
    for n in nodes:
        if not isinstance(n, _NODES):
            raise ExprError(f"{type(n).__name__} is not allowed")
    if _kind(tree.body, columns) != "x":
        raise ExprError("the formula must give a column-shaped result")
    return tree


def _kind(n: ast.AST, columns: Tuple[str, ...]) -> str:
    """'x' for a frame, 'num' for a plain number. Checks names, operators, arities and windows as it goes."""
    if isinstance(n, ast.Constant):
        if isinstance(n.value, bool) or not isinstance(n.value, (int, float)) or not math.isfinite(n.value) or abs(n.value) > 1e6:
            raise ExprError("only finite numbers up to 1e6 are allowed as constants")
        return "num"
    if isinstance(n, ast.Name):
        if n.id not in columns:
            raise ExprError(f"unknown column {n.id[:30]!r}; allowed: {', '.join(columns)}")
        return "x"
    if isinstance(n, ast.UnaryOp):
        if not isinstance(n.op, (ast.USub, ast.UAdd)):
            raise ExprError("operator not allowed")
        return _kind(n.operand, columns)
    if isinstance(n, ast.BinOp):
        if not isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            raise ExprError("only + - * / are allowed")
        a, b = _kind(n.left, columns), _kind(n.right, columns)
        if isinstance(n.op, ast.Div) and isinstance(n.right, ast.Constant) and n.right.value == 0:
            raise ExprError("division by a zero constant")
        return "num" if a == b == "num" else "x"
    if isinstance(n, ast.Call):
        if not isinstance(n.func, ast.Name) or n.func.id not in OPERATORS or n.keywords:
            raise ExprError(f"unknown operator; allowed: {', '.join(OPERATORS)}")
        sig = OPERATORS[n.func.id][0]
        if len(n.args) != len(sig):
            raise ExprError(f"{n.func.id} takes {len(sig)} arguments")
        for arg, k in zip(n.args, sig):
            if k == "n":
                w = arg.value if isinstance(arg, ast.Constant) and type(arg.value) is int else None
                lo = 1 if n.func.id == "delta" else MIN_WINDOW
                if w is None or not lo <= w <= MAX_WINDOW:
                    raise ExprError(f"{n.func.id} window must be a whole number from {lo} to {MAX_WINDOW}")
            elif _kind(arg, columns) != "x":
                raise ExprError(f"{n.func.id} needs a column-shaped argument")
        return "x"
    raise ExprError(f"{type(n).__name__} is not allowed")


def evaluate(tree: ast.Expression, panel: Dict[str, pd.DataFrame]):
    """The formula over a panel of wide frames (date x coin). A walker over the checked nodes: there is no eval, exec or getattr here."""
    def ev(n):
        if isinstance(n, ast.Constant):
            return float(n.value)
        if isinstance(n, ast.Name):
            return panel[n.id].astype(float)
        if isinstance(n, ast.UnaryOp):
            v = ev(n.operand)
            return -v if isinstance(n.op, ast.USub) else v
        if isinstance(n, ast.BinOp):
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Add):
                return a + b
            if isinstance(n.op, ast.Sub):
                return a - b
            if isinstance(n.op, ast.Mult):
                return a * b
            if isinstance(b, float):
                if b == 0.0:
                    raise ExprError("division by a zero constant")
                return a / b
            return a / b.where(b.abs() > 1e-12)               # a zero divisor is missing, never infinity
        if isinstance(n, ast.Call):
            sig, fn = OPERATORS[n.func.id]
            args = [ev(a) if k == "x" else int(a.value) for a, k in zip(n.args, sig)]
            return fn(*args)
        raise ExprError("unreachable node")                    # compile_expr refuses everything else
    with np.errstate(all="ignore"):
        out = ev(tree.body)
    if not isinstance(out, pd.DataFrame):
        raise ExprError("the formula did not give a frame")
    return out.replace([np.inf, -np.inf], np.nan)


def canonical(tree: ast.Expression) -> str:
    """Spacing and parentheses do not make a new factor, so they are not a new trial."""
    return ast.unparse(tree)


def usable_columns(panel: Dict[str, pd.DataFrame]) -> Tuple[str, ...]:
    return tuple(c for c in COLUMNS if c in panel and panel[c] is not None)


# ------------------------------------------------------------------------------------------------ the prompt
SYSTEM = """You are a quantitative researcher on a crypto desk, proposing cross-sectional factors for perpetual futures. Each factor is one formula that gives, for every coin on every day, a score. The system goes long the highest-scored third and short the lowest-scored third of the most traded coins, rebalanced every few days, after costs and funding.

Reply with only a JSON array of objects, no prose and no code fence. Each object has two string fields:
name: short snake_case
expr: the formula, in the language below

Language. Columns (daily, one value per coin): {columns}. Operators: {ops}. Numbers, + - * / and a minus sign. Windows are whole-number literals from {lo} to {hi}. Nothing else: no variables, no attribute access, no pow, no conditionals, no other functions. rank and zscore compare coins on the same day; ts_* and delta and corr look back in time on one coin. Today's value is known at the day's close, so a formula may not use the future."""

OPS_HELP = {"ts_mean": "ts_mean(x, n) rolling mean", "ts_std": "ts_std(x, n) rolling standard deviation", "ts_rank": "ts_rank(x, n) rolling percentile of the last value",
            "delta": "delta(x, n) x minus x n days ago", "corr": "corr(x, y, n) rolling correlation", "rank": "rank(x) cross-sectional percentile",
            "zscore": "zscore(x) cross-sectional z-score", "log": "log(x)", "abs": "abs(x)", "sign": "sign(x)"}


def system_prompt(columns: Tuple[str, ...]) -> str:
    return SYSTEM.format(columns=", ".join(columns), ops="; ".join(OPS_HELP[o] for o in OPERATORS), lo=MIN_WINDOW, hi=MAX_WINDOW)


def build_brief(n: int, history: List[dict]) -> str:
    """Round 1 asks for fresh factors; later rounds add the development scores so the model can mutate the best and drop the worst.
    The scores are development Sharpe figures, never a holdout figure."""
    if not history:
        return f"Propose {n} factors. Vary the idea: momentum, reversal, volatility, volume pressure, funding, range, and combinations of them."
    scored = sorted((h for h in history if h.get("status") == "scored"), key=lambda h: -h["sharpe"])
    rows = scored[:FEEDBACK_TOP] + [h for h in scored[FEEDBACK_TOP:][-FEEDBACK_BOTTOM:]]
    lines = [f"{h['expr']}    development Sharpe {h['sharpe']:+.2f}, if one day late {h['late']:+.2f}, at double cost {h['double']:+.2f}" for h in rows]
    bad = [f"{h['expr'][:80]}    refused: {h['why']}" for h in history if h.get("status") == "refused"][-4:]
    return (f"Propose {n} new factors. Results so far (development data only, each Sharpe is after costs; a factor must beat about {DEV_SHARPE}, and the late "
            "and double-cost figures must stay above zero):\n" + "\n".join(lines) + ("\n\nRefused formulas, do not repeat the mistake:\n" + "\n".join(bad) if bad else "")
            + "\n\nMutate the best: change a window, swap a column, add a rank or a zscore, combine two. Do not return a formula already listed.")


# ------------------------------------------------------------------------------------------------ data
def truncate(panel: dict, Q: pd.DataFrame, F: pd.DataFrame, end: str = DEV_END):
    """Development data only. Rows after the development end are dropped before any formula sees them, so the loop cannot read the holdout
    by accident: the same truncation is what the tests check."""
    cut = lambda f: f.loc[:end] if isinstance(f, pd.DataFrame) else f
    return {k: cut(v) for k, v in panel.items()}, cut(Q), cut(F)


def attach(panel: dict, F: pd.DataFrame, metrics: Path = Path("data/metrics")) -> dict:
    """funding from the daily funding frame; oi from the cached Binance metrics if there are any (daily last of the hourly open interest in USD).
    No file, no oi column, and the prompt does not offer it."""
    out = dict(panel)
    out["funding"] = F.reindex(index=panel["close"].index, columns=panel["close"].columns)
    oi = {}
    for s in panel["close"].columns:
        p = Path(metrics) / f"{s}_1h.parquet"
        if p.exists():
            try:
                oi[s] = pd.read_parquet(p)["oi_usd"].resample("1D").last()
            except Exception:
                continue
    if oi:
        out["oi"] = pd.concat(oi, axis=1).reindex(index=panel["close"].index, columns=panel["close"].columns)
    return out


# ------------------------------------------------------------------------------------------------ scoring
def score_one(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame) -> Optional[dict]:
    """Cluster 266's measurements for one formula, on development only. None when there are under 200 days of returns."""
    sig = sig.reindex(index=P.index, columns=P.columns).astype(float)
    r, n = Z.sized(sig, P, Q, F, EVERY, DEV_START, DEV_END)
    if len(r.dropna()) < 200:
        return None
    late = sharpe(Z.sized(sig, P, Q, F, EVERY, DEV_START, DEV_END, delay=1)[0], 365)
    double = sharpe(Z.sized(sig, P, Q, F, EVERY, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
    return {"r": r, "trades": int(n), "sharpe": float(sharpe(r, 365)), "late": float(late), "double": float(double)}


def p_value(r: pd.Series) -> float:
    """One-sided p that the mean daily return is not above zero (a t on the daily mean, normal tail)."""
    r = r.dropna()
    if len(r) < 30 or r.std(ddof=1) == 0:
        return 1.0
    return float(0.5 * math.erfc((r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))) / math.sqrt(2)))


def verdict(row: dict, control: float, trials: int) -> dict:
    """The bar at a given trial count: cluster 266's development rule (Sharpe, late, double, control, the firm's gates with the deflated
    Sharpe at `trials`) and Bonferroni at the number of factors scored."""
    rep = report(row["r"], row["trades"], trials=trials)
    scored = trials - FIRM_TRIALS
    bonf = p_value(row["r"]) < ALPHA / max(1, scored)
    ok = bool(rep["sharpe"] > DEV_SHARPE and row["late"] > 0 and row["double"] > 0 and control <= 0 and rep["pass"] and bonf)
    return {"dsr": float(rep["dsr"]), "psr": float(rep["psr"]), "max_dd": float(rep["max_dd"]), "p": p_value(row["r"]), "bonferroni": bonf, "passes": ok}


def parse_reply(text: str) -> List[dict]:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        raise ValueError("no JSON array in reply")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, list):
        raise ValueError("reply was not an array")
    return [d for d in data if isinstance(d, dict) and isinstance(d.get("expr"), str)]


def run_loop(client, panel: dict, Q: pd.DataFrame, F: pd.DataFrame, rounds: int = 3, n: int = 8, placebo_n: int = PLACEBO_N,
             clock: Callable = lambda: datetime.now(timezone.utc)) -> dict:
    """Development only. `panel`, `Q`, `F` are cut at DEV_END here, whatever the caller passed. `client.complete(system, user)` is the idea
    mill's client (a fake in tests). Returns the whole record: every factor tried, each round's cluster line, and the final verdicts."""
    rounds, n = max(1, min(int(rounds), MAX_ROUNDS)), max(1, min(int(n), MAX_PER_ROUND))
    panel, Q, F = truncate(panel, Q, F)
    panel = attach(panel, F) if "funding" not in panel else panel
    cols = usable_columns(panel)
    P = panel["close"]
    control = Z.placebo(P, Q, F, EVERY, n=placebo_n)
    history: List[dict] = []
    seen: Dict[str, str] = {}
    kept: Dict[str, dict] = {}                     # canonical formula -> its scored row, with the return series
    clusters, errors = [], []
    for rnd in range(1, rounds + 1):
        try:
            reply = client.complete(system_prompt(cols), build_brief(n, history))
            proposals = parse_reply(reply.text)[:n]
        except Exception as e:                      # a bad or failed reply ends nothing: the round has no factors and is recorded
            errors.append({"round": rnd, "error": f"{type(e).__name__}: {str(e)[:200]}"})
            proposals = []
        for p in proposals:
            name, text = re.sub(r"[^a-z0-9_]", "_", str(p.get("name", "factor")).lower())[:40], p["expr"]
            row = {"round": rnd, "name": name, "expr": text[:MAX_CHARS]}
            try:
                tree = compile_expr(text, cols)
                row["expr"] = key = canonical(tree)
                if key in seen:
                    row.update(status="refused", why=f"already tried in round {seen[key]}")
                    history.append(row)
                    continue
                seen[key] = str(rnd)
                sig = evaluate(tree, panel)
                res = score_one(sig, P, Q, F)
            except ExprError as e:
                row.update(status="refused", why=str(e)[:120])
                history.append(row)
                continue
            except Exception as e:
                row.update(status="error", why=f"{type(e).__name__}: {str(e)[:100]}")
                history.append(row)
                continue
            if res is None:
                row.update(status="short", why="under 200 days of returns")
                history.append(row)
                continue
            row.update(status="scored", sharpe=res["sharpe"], late=res["late"], double=res["double"], trades=res["trades"])
            history.append(row)
            kept[row["expr"]] = {**row, "r": res["r"]}
        total = scored_total(history)
        trials = FIRM_TRIALS + total
        this = sum(1 for h in history if h["round"] == rnd and h.get("status") in TRIAL_STATUS)
        best = max((h for h in history if h["round"] == rnd and h.get("status") == "scored"), key=lambda h: h["sharpe"], default=None)
        clusters.append({"round": rnd, "proposed": len(proposals), "scored_this_round": this, "factors_scored_so_far": total, "trials_at_close": trials,
                         "best": ({"expr": best["expr"], "sharpe": best["sharpe"]} if best else None)})
    total = scored_total(history)
    trials = FIRM_TRIALS + total
    final = []
    for expr, row in kept.items():
        v = verdict(row, control, trials)
        final.append({k: row[k] for k in ("round", "name", "expr", "sharpe", "late", "double", "trades")} | v)
    final.sort(key=lambda x: -x["dsr"])
    return {"run_id": clock().strftime("%Y%m%dT%H%M%SZ"), "created": clock().isoformat(timespec="seconds"), "rounds_run": len(clusters),
            "factors_scored": total, "trials_counted": trials, "control_sharpe": control, "every_days": EVERY, "columns": list(cols),
            "clusters": clusters, "errors": errors, "rows": final, "passed": [f["expr"] for f in final if f["passes"]],
            "refused": [{k: h[k] for k in ("round", "expr", "why")} for h in history if h.get("status") == "refused"],
            "holdout": "locked"}


TRIAL_STATUS = ("scored", "short", "error")


def scored_total(history: List[dict]) -> int:
    """Factors that reached the harness: scored, too short, or failed while evaluated or scored (counted, which is the stricter way). A formula
    refused as text, or a repeat, never ran and is not a trial."""
    return sum(1 for h in history if h.get("status") in TRIAL_STATUS)


# ------------------------------------------------------------------------------------------------ the holdout
def open_holdout(result: dict, panel_loader: Callable = Z.load_panel, opened: Path = OPENED) -> dict:
    """Opens the locked period once, for the passing factor with the highest development deflated Sharpe, and for nothing else.
    Refuses with no passer, and refuses a second opening under this registration whatever the run: the record in `opened` is written
    before the holdout is read, so a crash does not give a second look."""
    if not result.get("passed"):
        raise SystemExit("no factor passed development, so the holdout stays locked")
    if Path(opened).exists() and Path(opened).read_text(encoding="utf-8").strip():
        raise SystemExit("the holdout was already opened under this registration; a new run needs a new registration")
    top = max((f for f in result["rows"] if f["passes"]), key=lambda f: f["dsr"])
    Path(opened).parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{result['run_id']} {top['expr']}\n")
    panel, Q, F = panel_loader()
    panel = attach(panel, F) if "funding" not in panel else panel
    P = panel["close"]
    sig = evaluate(compile_expr(top["expr"], usable_columns(panel)), panel).reindex(index=P.index, columns=P.columns)
    r, _ = Z.sized(sig, P, Q, F, EVERY, HOLD_START, HOLD_END)
    late = sharpe(Z.sized(sig, P, Q, F, EVERY, HOLD_START, HOLD_END, delay=1)[0], 365)
    double = sharpe(Z.sized(sig, P, Q, F, EVERY, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
    sr = sharpe(r, 365)
    return {"expr": top["expr"], "sharpe": float(sr), "late": float(late), "double": float(double), "survives": bool(sr > HOLD_SHARPE and late > 0 and double > 0)}


# ------------------------------------------------------------------------------------------------ command line
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rounds", type=int, default=3, help=f"at most {MAX_ROUNDS}")
    ap.add_argument("--per-round", type=int, default=8, help=f"at most {MAX_PER_ROUND}")
    ap.add_argument("--print-brief", action="store_true")
    ap.add_argument("--open-holdout", action="store_true", help="once, for the top factor that passed development in reports/factor_loop.json")
    a = ap.parse_args(argv)
    if a.print_brief:
        print(system_prompt(COLUMNS), "\n\n", build_brief(a.per_round, []))
        return 0
    if a.open_holdout:
        res = open_holdout(json.loads(REPORT.read_text(encoding="utf-8")))
        res_all = json.loads(REPORT.read_text(encoding="utf-8"))
        res_all["holdout"] = res
        REPORT.write_text(json.dumps(res_all, indent=1, default=str), encoding="utf-8")
        print("holdout:", res)
        return 0
    from . import idea_mill
    from .desk.llm import AbliterationClient
    key = idea_mill._key()
    if not key:
        print("ABLITERATION_API_KEY is not set", file=sys.stderr)
        return 2
    panel, Q, F = Z.load_panel()
    out = run_loop(AbliterationClient(key, max_tokens=idea_mill.MAX_TOKENS), panel, Q, F, a.rounds, a.per_round)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"{out['rounds_run']} rounds, {out['factors_scored']} factors scored, trials counted {out['trials_counted']}, errors: {len(out['errors'])}")
    for f in out["rows"][:10]:
        print(f"{f['expr'][:70]:70s} SR {f['sharpe']:+5.2f} DSR {f['dsr']:.2f} late {f['late']:+5.2f} double {f['double']:+5.2f} {'PASSES' if f['passes'] else 'fails'}")
    print("passed development:", out["passed"] or "none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
