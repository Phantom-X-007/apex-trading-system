"""Why the testnet copy and its paper runner earn different amounts: the gap between them split into its causes.

python -m apex.live.testnet_gap                 stack_max, from the first testnet cycle to the last
python -m apex.live.testnet_gap --runner stack_c

Reads the journals and fill logs only, plus public hourly candles from mainnet and testnet. No keys, no orders, nothing in the runners changes.

The testnet account holds the same book as the paper runner in three ways it cannot help: its prices are testnet's own (thin books that wander
from mainnet), it cannot send an order under $10 or to a market with no book, and some legs have no testnet market at all and stay on a paper
shadow. So its return is not a measure of the book. This says how much of the difference each cause explains:

  testnet prices   what the testnet legs earned at testnet prices, less what the same positions would have earned at mainnet prices
  tracking         what the testnet account held (real and shadow legs), less what the paper runner held, both at mainnet prices
  fees, slippage   paid on real testnet fills
  rest             funding, the hedge's spot leg, fills inside the hour, and anything this model does not see

Positions are rebuilt from the fills, valued at each hour's close, as a share of the equity of that hour. It is an accounting of one short
record, not a test, and adds no trial.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

EXEC = Path("state/hl_core_exec")
MAINNET = "https://api.hyperliquid.xyz/info"
TESTNET = "https://api.hyperliquid-testnet.xyz/info"
TRANSFER = 0.10              # as hl_scoreboard: a cycle's equity change past this is a deposit, not a return
SPOT = "HYPE"                # the hedge's spot leg is HYPE, valued at the perp's mainnet price
OUT = "gap.json"


def _lines(path: Path) -> List[dict]:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def equity_series(journal: Iterable[dict]) -> pd.Series:
    rows = [(_utc(j["ran"]), float(j["equity"])) for j in journal if j.get("equity") and j.get("ran")]
    return pd.Series(dict(rows)).sort_index() if rows else pd.Series(dtype=float)


def journal_return(eq: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[float, int]:
    """(return between the cycles inside the span, transfers left out)."""
    eq = eq[(eq.index >= start) & (eq.index <= end)]
    level, moved = 1.0, 0
    for a, b in zip(eq.values, eq.values[1:]):
        if abs(b / a - 1) > TRANSFER:
            moved += 1
            continue
        level *= b / a
    return level - 1, moved


def journal_fills(journal: Iterable[dict]) -> pd.DataFrame:
    """The paper runner's trades from its journal: one row per filled order, and the hedge's spot orders as SPOT."""
    rows = []
    for j in journal:
        if not j.get("ran"):
            continue
        t = _utc(j["ran"])
        side = {o["coin"]: o["side"] for o in j.get("orders") or []}
        for f in j.get("fills") or []:
            q = f.get("filled_qty") or 0.0
            if f.get("ok") and q and f["coin"] in side:
                rows.append((t, f["coin"], side[f["coin"]] * q, "paper"))
        for s in j.get("spot_orders") or []:
            if s.get("ok") and s.get("qty"):
                rows.append((t, "spot:" + SPOT, s["side"] * s["qty"], "paper"))
    return pd.DataFrame(rows, columns=["t", "coin", "qty", "kind"])


def log_fills(real: Iterable[dict], shadow: Iterable[dict]) -> pd.DataFrame:
    """The testnet copy's trades from its two fill logs. kind is 'real' for a testnet fill and 'shadow' for a leg kept on paper."""
    rows = []
    for kind, recs in (("real", real), ("shadow", shadow)):
        for r in recs:
            q = r.get("filled") or 0.0
            if r.get("ok") and q:
                coin = "spot:" + SPOT if r.get("kind") == "spot" else r["coin"]
                rows.append((_utc(r["t"]), coin, r["side"] * q, kind))
    return pd.DataFrame(rows, columns=["t", "coin", "qty", "kind"])


def costs(real: Iterable[dict]) -> Tuple[float, float, float]:
    """(fees, slippage, notional) in dollars over the real testnet fills."""
    fee = slip = ntl = 0.0
    for r in real:
        if r.get("ok") and r.get("filled") and r.get("avg_px"):
            n = abs(r["filled"] * r["avg_px"])
            ntl += n
            fee += r.get("fee") or 0.0
            slip += n * (r.get("slippage_bp") or 0.0) / 1e4
    return fee, slip, ntl


def positions(fills: pd.DataFrame, hours: pd.DatetimeIndex) -> pd.DataFrame:
    """Units held at the start of each hour: every fill up to then."""
    if not len(fills):
        return pd.DataFrame(0.0, index=hours, columns=[])
    f = fills.assign(h=fills["t"].dt.ceil("h"))
    p = f.groupby(["h", "coin"])["qty"].sum().unstack("coin").fillna(0.0)
    return p.reindex(p.index.union(hours)).fillna(0.0).cumsum().reindex(hours)


def price_pnl(pos: pd.DataFrame, px: pd.DataFrame, equity: pd.Series) -> pd.Series:
    """Each coin's price gain over the span as a share of equity, hour by hour. A coin with no price is left out and reads as NaN."""
    px = px.reindex(index=pos.index, columns=pos.columns)
    eq = equity.reindex(equity.index.union(pos.index)).ffill().bfill().reindex(pos.index)
    gain = (pos * (px.shift(-1) - px)).div(eq, axis=0)
    return gain.sum(axis=0, min_count=1).where(px.notna().any(axis=0))


def _price_key(coin: str) -> str:
    return coin.split(":", 1)[1] if coin.startswith("spot:") else coin


def fetch_closes(coins: Iterable[str], start: pd.Timestamp, end: pd.Timestamp, url: str = MAINNET, post: Optional[Callable] = None, pause: float = 0.6) -> pd.DataFrame:
    """Hourly prices at each hour's start, from public candles (the close of the candle before). A coin the venue does not answer for is left out."""
    if post is None:
        from .. import http_keepalive
        post = http_keepalive.post                             # requests.post on a kept-alive connection: the same reads, without a handshake each
    out = {}
    for c in sorted(set(coins)):
        body = {"type": "candleSnapshot", "req": {"coin": c, "interval": "1h", "startTime": int((start - pd.Timedelta(hours=2)).timestamp() * 1000), "endTime": int((end + pd.Timedelta(hours=1)).timestamp() * 1000)}}
        try:
            time.sleep(pause)
            r = post(url, json=body, timeout=30)
            r.raise_for_status()
            rows = r.json()
        except Exception:                                      # one coin the venue will not answer for must not stop the others
            continue
        if rows:
            out[c] = pd.Series({pd.Timestamp(x["t"], unit="ms") + pd.Timedelta(hours=1): float(x["c"]) for x in rows})
    return pd.DataFrame(out)


def gap(runner: str = "stack_max", exec_dir: Path = EXEC, closes: Callable = fetch_closes) -> dict:
    state = Path(exec_dir) / runner
    t_j, p_j = _lines(state / "testnet" / "journal.jsonl"), _lines(state / "journal.jsonl")
    real, shadow = _lines(state / "testnet_fills.jsonl"), _lines(state / "testnet" / "shadow_fills.jsonl")
    t_eq, p_eq = equity_series(t_j), equity_series(p_j)
    if len(t_eq) < 2 or len(p_eq) < 1:
        return {"runner": runner, "status": "not enough cycles yet"}
    start, end = t_eq.index[0], t_eq.index[-1]
    hours = pd.date_range(start.ceil("h"), end.floor("h"), freq="h")
    if len(hours) < 2:
        return {"runner": runner, "status": "not enough hourly marks yet"}
    t_f, p_f = log_fills(real, shadow), journal_fills(p_j)
    if not t_f["coin"].str.startswith("spot:").any():          # the hedge's spot leg is kept on paper and logged only in the journal
        spot = journal_fills(t_j)
        t_f = pd.concat([t_f, spot[spot["coin"].str.startswith("spot:")].assign(kind="shadow")], ignore_index=True)
    t_pos, p_pos = positions(t_f, hours), positions(p_f, hours)
    real_coins = sorted(set(t_f.loc[t_f["kind"] == "real", "coin"]))
    coins = sorted(set(t_pos.columns) | set(p_pos.columns))
    main = closes({_price_key(c) for c in coins}, hours[0], hours[-1], MAINNET)
    test = closes(real_coins, hours[0], hours[-1], TESTNET)
    main_px = pd.DataFrame({c: main[_price_key(c)] for c in coins if _price_key(c) in main})
    real_pos = positions(t_f[t_f["kind"] == "real"], hours)
    priced = [c for c in real_pos.columns if c in test and c in main_px]
    at_test = price_pnl(real_pos[priced], test, t_eq)
    at_main = price_pnl(real_pos[priced], main_px, t_eq)
    all_main, paper_main = price_pnl(t_pos, main_px, t_eq), price_pnl(p_pos, main_px, p_eq)
    by_coin = pd.DataFrame({"testnet_prices": at_test - at_main, "tracking": all_main.reindex(coins).fillna(0.0) - paper_main.reindex(coins).fillna(0.0)}).fillna(0.0)
    real_window = [r for r in real if r.get("t") and start <= _utc(r["t"]) <= end]
    skipped = [r for r in _lines(state / "testnet_skipped.jsonl") if r.get("t") and start <= _utc(r["t"]) <= end]
    fee, slip, ntl = costs(real_window)
    execution = {
        "filled_orders": sum(bool(r.get("ok") and r.get("filled")) for r in real_window),
        "minimum_rejections": sum(not r.get("ok") and "minimum" in str(r.get("error", "")).lower() for r in real_window),
        "no_book_rejections": sum(not r.get("ok") and "could not immediately match" in str(r.get("error", "")).lower() for r in real_window),
        "minimum_skips": len(skipped),
    }
    eq0 = float(t_eq.reindex(hours, method="ffill").bfill().mean())
    r_test, moved = journal_return(t_eq, start, end)
    r_paper, _ = journal_return(p_eq, p_eq.index[p_eq.index <= start].max() if (p_eq.index <= start).any() else p_eq.index[0], end)
    m_paper = float(paper_main.sum())
    parts = {"testnet_prices": float(by_coin["testnet_prices"].sum()), "tracking": float(by_coin["tracking"].sum()), "fees": -fee / eq0, "slippage": -slip / eq0}
    parts["rest"] = r_test - m_paper - sum(parts.values())
    unpriced = sorted(c for c in coins if _price_key(c) not in main) + sorted(c for c in real_pos.columns if c not in priced)
    out = {"runner": runner, "status": "ok", "from": str(start), "to": str(end), "hours": len(hours), "testnet_return": r_test, "transfers_left_out": moved,
           "paper_return_journal": r_paper, "paper_price_gain_modelled": m_paper, "gap_to_paper_prices": r_test - m_paper, "parts": parts,
           "execution": execution, "real_legs": len(real_coins), "shadow_legs": len(set(t_f.loc[t_f["kind"] == "shadow", "coin"])), "fill_notional": ntl, "unpriced": sorted(set(unpriced)),
           "testnet_price_worst": by_coin["testnet_prices"].sort_values().head(6).round(5).to_dict(), "testnet_price_best": by_coin["testnet_prices"].sort_values().tail(4).round(5).to_dict(),
           "tracking_worst": by_coin["tracking"].sort_values().head(6).round(5).to_dict(), "tracking_best": by_coin["tracking"].sort_values().tail(4).round(5).to_dict()}
    (state / "testnet").mkdir(parents=True, exist_ok=True)
    (state / "testnet" / OUT).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


def lines(g: dict) -> List[str]:
    if g.get("status") != "ok":
        return [f"Testnet gap, {g.get('runner')}: {g.get('status')}"]
    p = g["parts"]
    fmt = lambda d: ", ".join(f"{k} {v:+.2%}" for k, v in d.items())
    out = [f"Testnet gap, {g['runner']}: {g['from'][:16]} to {g['to'][:16]} UTC, {g['hours']} hours",
           f"  testnet copy {g['testnet_return']:+.2%} (journal, {g['transfers_left_out']} transfer left out); paper book's price gain over the same hours {g['paper_price_gain_modelled']:+.2%} (its journal: {g['paper_return_journal']:+.2%})",
           f"  gap {g['gap_to_paper_prices']:+.2%} =",
           f"    testnet prices   {p['testnet_prices']:+.2%}   testnet's own marks against mainnet, on the {g['real_legs']} legs really held there",
           f"    tracking         {p['tracking']:+.2%}   held against the paper book at mainnet prices: orders under $10, markets with no book, rounding",
           f"    fees             {p['fees']:+.2%}",
           f"    slippage         {p['slippage']:+.2%}   on ${g['fill_notional']:,.0f} of real fills",
           f"    rest             {p['rest']:+.2%}   funding, the spot hedge, fills inside the hour",
           f"  testnet prices, worst: {fmt(g['testnet_price_worst'])}", f"  testnet prices, best: {fmt(g['testnet_price_best'])}",
           f"  tracking, worst: {fmt(g['tracking_worst'])}", f"  tracking, best: {fmt(g['tracking_best'])}"]
    if g["unpriced"]:
        out.append(f"  no price found, left out: {', '.join(g['unpriced'])}")
    if "execution" in g:
        e = g["execution"]
        out.append(f"  execution: {e['filled_orders']} filled; {e['minimum_rejections']} minimum rejections; "
                   f"{e['minimum_skips']} skipped below minimum; {e['no_book_rejections']} no-book rejections")
    return out


def status_line(runner: str = "stack_max", exec_dir: Path = EXEC) -> str:
    """The last computed split, for the status board. Empty until the gap has been run once."""
    p = Path(exec_dir) / runner / "testnet" / OUT
    if not p.exists():
        return ""
    g = json.loads(p.read_text(encoding="utf-8"))
    if g.get("status") != "ok":
        return ""
    q = g["parts"]
    return (f"  testnet against paper, to {g['to'][:13]}h: gap {g['gap_to_paper_prices']:+.2%} = testnet prices {q['testnet_prices']:+.2%}, tracking {q['tracking']:+.2%}, "
            f"fees and slippage {q['fees'] + q['slippage']:+.2%}, rest {q['rest']:+.2%} (python -m apex.live.testnet_gap)")


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("--runner", default="stack_max")
    x = a.parse_args()
    print("\n".join(lines(gap(x.runner))))
