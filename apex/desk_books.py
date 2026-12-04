"""Desk books: fourteen paper strategies on the sources no backtest can reach, traded once a day at live prices, from 2026-11-11 forward only.

python -m apex.desk_books          decide today's books if they are due, then the table
python -m apex.desk_books show

Why this exists. The forward desk scores signals; the owner asked for strategies. A strategy is a signal with a clock, a holding rule and a cost.
These are the tradable form of the sources that have no history to spend (leaderboard wallets' positions, the wallets on the tape, the learner):
one decision a day, a band so that a coin is not traded in and out at the edge of a rank, and real mid prices read at the moment of the decision.
There is no backtest of any of them and there cannot be one. Each started flat on 2026-11-11.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 46, written before the first decision)
Clock     once a UTC day, at the first hourly tick after the tape lab has built the 23:00 hour, and not after 12:00 (a day missed stays as it was).
Signals   read at the close of the 23:00 hour, crypto perps only, a coin needing the tape lab's eligibility in that hour. If the recorder missed
          that hour, the 22:00 and then the 21:00 hour stand in, and the wallet snapshot is the newest of those three hours:
  whale_follow    wallet book ranked_pos: what the 150 ranked wallets hold, over their account values
  whale_edge      wallet book edge_pos: ranked less the 150 big wallets
  whale_fresh     wallet book ranked_chg: the 24-hour change of ranked_pos
  whale_breadth   ranked wallets long the coin less ranked wallets short it, over all ranked wallets read (5 holders needed): how many, not how much
  informed_flow   the tape lab's skill_flow summed over the last 24 hours (12 needed)
  learner_day     the learner's 24-hour ridge prediction
  desk_blend      the mean of the six signals above after each is ranked across coins to [-0.5, 0.5]; a coin needs three of them
  twap_follow     added the same day, before any decision (section 47): signed TWAP dollars declared for the next 24 hours over the last 24
                  hours' taker volume (apex/declared_flow.py); not part of the blend
  kronos_day      added the same day, before any decision (section 48): the Kronos price model's 24-hour forecast (k24), the newest one made
                  in the 3 hours before the reading; not part of the blend
  gbm_day         added with it: the learner's 24-hour gradient boosting prediction, the non-linear twin of learner_day; not part of the blend
  kronos_whale    added with it: the mean of kronos_day and whale_follow after each is ranked across coins to [-0.5, 0.5], a coin needing
                  both: the outside model and the ranked wallets agreeing
  twap_abort      section 51: fade actually abandoned native TWAP quantity, available only after lifecycle poll completes; 12 nonzero
                  observed crypto coins required, no stale/failed poll used; separate from unchanged scheduled-flow books
  lever_fade      section 56: wallet_book.lever_tilt on the reading's wallet snapshot (both cohorts): where the levered money is long, short
  fresh_fade      section 56: minus fresh_flow (apex/fresh_flow.py) summed over the last 24 hours, 12 hours needed; no value before 2026-12-04
Holding   a coin is bought when its signal is in the top fifth of the day's eligible coins and kept until it leaves the top two fifths; sold short
          in the bottom fifth and kept until it leaves the bottom two fifths. Equal weight, half the book long and half short. Fewer than 12
          coins with a signal, or an empty side, and the book goes flat.
Prices    every coin's mid from the venue's public allMids at the decision. The day's return is yesterday's weights on the change in those
          mids, less 7 bp on every dollar traded (the tape lab's cost), less the funding the tape recorded over the hours held.
          An hour the tape missed is charged the coin's mean recorded rate over the hours held, and the count of such hours is journalled
          (section 56: a missing hour had blocked every book for good, since the window start never moves); a coin with no recorded hour in
          the window is charged nothing and counted the same way.
          Section 57: a held coin absent from allMids (delisted or renamed) and wanted by no book is closed at its last tape close at or
          before the decision, with the 7 bp cost, and journalled as closed_unpriced; no tape close, or a mid present but invalid, still blocks.
Reading   at 28, 56, 112 and 182 daily returns of a book: CANDIDATE if the net daily return has t >= 3.9 and is positive in both halves; it
          then earns one registered cluster and an order runner on paper. FLAT at day 182 otherwise. 14 books at four looks: 1,208 reads
          with the lab, the desk, the timing model and declared flow, and the bar stays. Figures before a look decide nothing.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from . import declared_flow, fresh_flow, kronos_fwd, tape_lab as tl, tape_learner, twap_lifecycle, wallet_book

STATE = Path("state/desk_books")
BOOKS = ("whale_follow", "whale_edge", "whale_fresh", "whale_breadth", "informed_flow", "learner_day", "desk_blend", "twap_follow", "kronos_day", "gbm_day", "kronos_whale", "twap_abort", "lever_fade", "fresh_fade")
ENTER, EXIT = 0.8, 0.6          # percentile to enter the long side and to stay in it; the short side mirrors them
COST_BP = tl.COST_BP
LAST_HOUR = 12                  # no decision after 12:00 UTC: by then the 23:00 reading is stale
FLOW_H, FLOW_MIN = 24, 12
STAND_IN_H = 2                  # REGISTERED (HL_EDGE section 46): the 22:00 then 21:00 hours stand in for a missed 23:00. Do not widen here:
                                # a wider window is a different rule, proposed as separately labelled books in docs/pending/W62_DESK_BOOKS_WIDE_WINDOW.md
MISSES = "misses.jsonl"         # W62 A2: one line per (day, status) a decision did not happen, so a lost day is visible, never silent
BLEND_MIN = 3
INFO = "https://api.hyperliquid.xyz/info"


def live_mids() -> Dict[str, float]:
    r = requests.post(INFO, json={"type": "allMids"}, timeout=30)
    r.raise_for_status()
    return {k: float(v) for k, v in r.json().items()}


def breadth(d: pd.DataFrame) -> pd.Series:
    """Ranked wallets long a coin less those short it, over all ranked wallets read in the snapshot."""
    d = d[(d["cohort"] == "ranked") & (d["av"] >= 1_000.0)]
    n = d["wallet"].nunique()
    h = d[d["coin"] != ""]
    if not n or not len(h):
        return pd.Series(dtype=float)
    g = np.sign(h["szi"]).groupby(h["coin"])
    return (g.sum() / n).where(g.size() >= wallet_book.MIN_HOLDERS).dropna()


def signals(row: pd.Timestamp, p: Dict[str, pd.DataFrame], wallet_state: Path = wallet_book.STATE, learner_state: Path = tape_learner.STATE, twap_state: Path = declared_flow.STATE, kronos_state: Path = kronos_fwd.STATE, fresh_state: Path = fresh_flow.STATE,
            lifecycle_state: Path = twap_lifecycle.STATE, stand_in_h: int = STAND_IN_H) -> Dict[str, pd.Series]:
    """Every book's signal at the close of hour `row`, on the coins eligible in that hour. `stand_in_h` is the registered STAND_IN_H for the
    scored books; only a separately registered book may pass another value (every hour tried is at or before `row`, so any value is causal)."""
    close, ntl = p["mid_close"], p["ntl"]
    tries = [row - pd.Timedelta(hours=k) for k in range(int(stand_in_h) + 1)]
    coins: List[str] = []
    for r in tries:
        if r in close.index:
            ok = (ntl.loc[r] >= tl.MIN_NTL) & p["spread_bp"].loc[r].notna() & close.loc[r].notna()
            coins = [c for c in close.columns if ok.get(c, False) and tl.universe_of(c) == "crypto"]
            if len(coins) >= tl.MIN_COINS:
                break
    if len(coins) < tl.MIN_COINS:
        return {}
    wrow = next((t for t in tries if wallet_book.snap_path(wallet_state, t).exists()), None)
    row = r
    idx = close.index[close.index <= tries[0]]
    out: Dict[str, pd.Series] = {}
    w = wallet_book.signals(idx, wallet_state)
    idx = close.index[close.index <= row]
    for book, key in (("whale_follow", "ranked_pos"), ("whale_edge", "edge_pos"), ("whale_fresh", "ranked_chg")):
        if wrow is not None and key in w and wrow in w[key].index:
            out[book] = w[key].loc[wrow]
    if wrow is not None:
        snap = pd.read_parquet(wallet_book.snap_path(wallet_state, wrow))
        out["whale_breadth"] = breadth(snap)
        out["lever_fade"] = wallet_book.lever_tilt(snap)
    sf = p["skill_flow"].loc[idx].iloc[-FLOW_H:]
    out["informed_flow"] = sf.sum(min_count=FLOW_MIN)
    learned = tape_learner.signals(idx, learner_state)
    lr, gb = learned.get("ridge_24"), learned.get("gbm_24")
    if lr is not None and row in lr.index:
        out["learner_day"] = lr.loc[row]
    out = {k: v.reindex(coins).dropna().astype(float) for k, v in out.items()}
    ranks = pd.DataFrame({k: (v.rank() - 1) / max(len(v) - 1, 1) - 0.5 for k, v in out.items() if len(v) >= tl.MIN_COINS})
    if len(ranks.columns):
        out["desk_blend"] = ranks.mean(axis=1).where(ranks.notna().sum(axis=1) >= BLEND_MIN).dropna()
    tw = declared_flow.signal({"mid_close": close.loc[[row]], "ntl": p["ntl"].loc[idx].iloc[-FLOW_H:].sum().to_frame(row).T / FLOW_H}, twap_state, ahead_h=FLOW_H, volume_h=1) if len(declared_flow.load(twap_state)) else None
    if tw is not None and row in tw.index:
        out["twap_follow"] = tw.loc[row].reindex(coins).dropna().astype(float)
    k = kronos_fwd.signals(idx, kronos_state).get("k24")
    if k is not None and row in k.index:
        out["kronos_day"] = k.loc[row].reindex(coins).dropna().astype(float)
    if gb is not None and row in gb.index:
        out["gbm_day"] = gb.loc[row].reindex(coins).dropna().astype(float)
    if len(out.get("kronos_day", [])) >= tl.MIN_COINS and "whale_follow" in ranks:
        out["kronos_whale"] = pd.concat([ranks["whale_follow"], (out["kronos_day"].rank() - 1) / (len(out["kronos_day"]) - 1) - 0.5], axis=1).dropna().mean(axis=1)
    if row >= fresh_flow.DEFINED_FROM:
        fr = fresh_flow.signal({"mid_close": close.loc[idx].iloc[-FLOW_H:], "ntl": p["ntl"].loc[idx].iloc[-FLOW_H:]}, fresh_state)
        out["fresh_fade"] = (-fr.sum(min_count=FLOW_MIN)).reindex(coins).dropna().astype(float)
    abort = twap_lifecycle.signal(row, p, lifecycle_state, value_at_mid=False)
    if twap_lifecycle.available(lifecycle_state, row + pd.Timedelta(hours=1)):
        out["twap_abort"] = abort.reindex(coins).dropna()
    return {k: v for k, v in out.items() if len(v) or k == "twap_abort"}


def target(sig: pd.Series, held: Dict[str, float]) -> Dict[str, float]:
    """The holding rule. `held` is yesterday's weights, used only for which side each coin was on."""
    if len(sig) < tl.MIN_COINS:
        return {}
    pct = (sig.rank(method="first") - 1) / (len(sig) - 1)
    longs = [c for c in sig.index if pct[c] >= ENTER or (held.get(c, 0.0) > 0 and pct[c] >= EXIT)]
    shorts = [c for c in sig.index if pct[c] <= 1 - ENTER or (held.get(c, 0.0) < 0 and pct[c] <= 1 - EXIT)]
    if not longs or not shorts:
        return {}
    return {**{c: 0.5 / len(longs) for c in longs}, **{c: -0.5 / len(shorts) for c in shorts}}


def journal(state: Path = STATE) -> List[dict]:
    p = Path(state) / "journal.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def funding_paid(weights: Dict[str, float], p: Dict[str, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Funding over the hours held that the tape recorded: a long pays a positive rate."""
    if not weights:
        return 0.0
    return funding_detail(weights, p, start, end)[0]


def funding_detail(weights: Dict[str, float], p: Dict[str, pd.DataFrame], start: pd.Timestamp, end: pd.Timestamp) -> Tuple[float, int]:
    """(funding paid, coin-hours estimated). A missing hour is charged the coin's mean recorded rate in the window; none recorded, nothing."""
    if not weights:
        return 0.0, 0
    hours = pd.date_range(start.floor("h"), end.floor("h"), freq="h", inclusive="left")
    f = p["funding"].reindex(index=hours, columns=list(weights)).astype(float)
    f = f.where(np.isfinite(f))
    est = int(f.isna().sum().sum())
    f = f.fillna(f.mean()).fillna(0.0)
    return float(sum(w * f[c].sum() for c, w in weights.items())), est


def tape_close(p: Dict[str, pd.DataFrame], coin: str, at: pd.Timestamp) -> Optional[float]:
    """The coin's last finite, positive recorded close at or before `at`; None when the tape has none."""
    close = p["mid_close"]
    if coin not in close.columns:
        return None
    x = pd.to_numeric(close[coin][close.index <= at], errors="coerce")
    x = x[np.isfinite(x) & (x > 0)]
    return float(x.iloc[-1]) if len(x) else None


def misses(state: Path = STATE) -> List[dict]:
    p = Path(state) / MISSES
    out = []
    for line in p.read_text(encoding="utf-8").splitlines() if p.exists() else ():
        try:
            out.append(json.loads(line))
        except ValueError:                                     # a torn last line is not a reason to lose the others
            continue
    return out


def _note_miss(state: Path, day: str, status: str, now: pd.Timestamp) -> None:
    """Appends (day, status) once. Observability only: it never makes a decision, and a day past LAST_HOUR is never decided afterwards."""
    if any(m.get("day") == day and m.get("status") == status for m in misses(state)):
        return
    try:
        Path(state).mkdir(parents=True, exist_ok=True)
        with open(Path(state) / MISSES, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"day": day, "status": status, "first_seen": str(now)}) + "\n")
    except OSError:
        pass


def missed_days(state: Path = STATE) -> List[dict]:
    """Days lost for good: the deadline passed with no book decided. Each with the last reason seen before the deadline."""
    decided = {j["day"] for j in journal(state)}
    by_day: Dict[str, List[str]] = {}
    for m in misses(state):
        by_day.setdefault(m["day"], []).append(m["status"])
    out = []
    for day, seen in sorted(by_day.items()):
        if "past the hour for today" in seen and day not in decided:
            why = [x for x in seen if x != "past the hour for today"]
            out.append({"day": day, "reason": why[-1] if why else "no tick before the deadline"})
    return out


def decide(state: Path = STATE, now: Optional[pd.Timestamp] = None, p: Optional[Dict[str, pd.DataFrame]] = None, mids: Callable = live_mids, sig: Callable = signals) -> dict:
    """One decision a day for every book, appended once. Marks yesterday's weights first. A day that ends undecided is journalled in
    MISSES with its reason (W62 A2); the rule itself is the registered one."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out = _decide(state, now, p, mids, sig)
    day = str(now.floor("D").date())
    decided_today = any(j["day"] == day for j in journal(state))
    if out.get("status") not in ("ok", "decided today", "awaiting source") and not decided_today:
        _note_miss(state, day, str(out.get("status")), now)
    return out


def _decide(state: Path, now: pd.Timestamp, p: Optional[Dict[str, pd.DataFrame]], mids: Callable, sig: Callable) -> dict:
    day, row = now.floor("D"), now.floor("D") - pd.Timedelta(hours=1)
    past = journal(state)
    done = {j["book"] for j in past if j["day"] == str(day.date())}
    if set(BOOKS) <= done:
        return {"status": "decided today"}
    if now.hour >= LAST_HOUR:
        return {"status": "past the hour for today"}
    p = p if p is not None else tl.panel()
    if not p or p["mid_close"].index.max() < row:
        return {"status": "waiting for the 23:00 hour"}
    s = sig(row, p)
    if not s:
        return {"status": "no reading for today"}                # the recorder missed the evening: nothing is decided, nothing is written
    px = mids()
    if "twap_abort" in s:
        abort_coins = s["twap_abort"].index
        bad = sorted(c for c in abort_coins if c not in px or not np.isfinite(px[c]) or px[c] <= 0)
        if bad:
            return {"status": "missing or invalid mids", "coins": bad}
        s = dict(s)
        s["twap_abort"] = s["twap_abort"] * pd.Series(px).reindex(abort_coins)
    last = {j["book"]: j for j in past}                        # the newest line of each book
    pending = [b for b in BOOKS if b not in done and (b != "twap_abort" or b in s)]
    if not pending:
        return {"status": "awaiting source"}
    targets = {book: target(s.get(book, pd.Series(dtype=float)), last.get(book, {}).get("weights", {})) for book in pending}
    wanted = set().union(*(set(w) for w in targets.values()))
    needed = set().union(*(set(last.get(b, {}).get("weights", {})) for b in pending), wanted)
    # A held coin the venue no longer lists (absent from allMids, not merely a bad
    # value) is closed at its last recorded tape close at or before the decision.
    unpriced = {c: tape_close(p, c, now) for c in needed if c not in px and c not in wanted}
    unpriced = {c: v for c, v in unpriced.items() if v is not None}
    bad = sorted(c for c in needed if c not in unpriced and (c not in px or not np.isfinite(px[c]) or px[c] <= 0))
    if bad:
        # A missing mark is unknown PnL, not a zero return or a free exit. Retry
        # this decision on a later tick without recording an unbalanced book.
        return {"status": "missing or invalid mids", "coins": bad}
    px = {**px, **unpriced}
    lines = []
    for book in pending:
        prev = last.get(book, {"weights": {}, "mids": {}, "equity": 1.0, "t": str(now)})
        w0 = prev["weights"]
        gross = sum(w * (px[c] / prev["mids"][c] - 1) for c, w in w0.items() if c in px and c in prev["mids"])
        fund, fund_est = funding_detail(w0, p, pd.Timestamp(prev["t"]), now)
        w1 = targets[book]
        cost = sum(abs(w1.get(c, 0.0) - w0.get(c, 0.0)) for c in set(w0) | set(w1)) * COST_BP / 1e4
        net = gross - fund - cost
        line = {"day": str(day.date()), "t": str(now), "book": book, "weights": {c: round(w, 6) for c, w in w1.items()}, "mids": {c: px[c] for c in w1},
                "coins_with_signal": int(len(s.get(book, []))), "gross": gross, "funding": fund, "funding_estimated_h": fund_est, "cost": cost, "net": net, "equity": prev["equity"] * (1 + net), "scored": bool(w0)}
        closed = sorted(c for c in w0 if c in unpriced)
        if closed:
            line["closed_unpriced"] = closed
        lines.append(line)
    Path(state).mkdir(parents=True, exist_ok=True)
    with open(Path(state) / "journal.jsonl", "a", encoding="utf-8") as f:
        for j in lines:
            f.write(json.dumps(j) + "\n")
    return {"status": "ok", "day": str(day.date()), "held": {j["book"]: len(j["weights"]) for j in lines}}


def summary(state: Path = STATE) -> List[dict]:
    """Per book: days scored (a day counts when weights were held over it), the return, and the reading at the newest look."""
    d = pd.DataFrame(journal(state))
    out = []
    for book in BOOKS:
        history = d[d["book"] == book] if len(d) else d
        g = history[history["scored"]] if len(history) else history
        # Opening from flat charges costs before a holding interval is scored.
        # Carry those cash flows into the next scored interval, without inventing
        # another day or omitting them from the verdict statistic.
        scored_returns, pending = [], 1.0
        for item in history.to_dict("records"):
            pending *= 1.0 + float(item["net"])
            if item["scored"]:
                scored_returns.append(pending - 1.0)
                pending = 1.0
        x = pd.Series(scored_returns, dtype=float)
        k = tl.look(len(x))
        row = {"book": book, "days": int(len(x)), "total": float(history.iloc[-1]["equity"] - 1) if len(history) else 0.0, "t": tl._t(x), "turnover_day": float(history["cost"].sum() / len(x) * 1e4 / COST_BP) if len(x) else 0.0,
               "held": int(len(d[d["book"] == book].iloc[-1]["weights"])) if len(d) and (d["book"] == book).any() else 0, "look_days": k, "verdict": "COLLECTING"}
        if k:
            t = tl._t(x.iloc[:k])
            row["look_t"] = t
            row["verdict"] = "CANDIDATE" if t >= tl.T_BAR and tl._halves_agree(x.iloc[:k]) else ("FLAT" if k == tl.CHECKPOINT_DAYS[-1] else "COLLECTING")
        out.append(row)
    return out


def status_line(state: Path = STATE) -> str:
    j = journal(state)
    if not j:
        return ""
    s = summary(state)
    cand = [r["book"] for r in s if r["verdict"] == "CANDIDATE"]
    parts = ", ".join(f"{r['book']} {r['total']:+.2%}" for r in s if r["days"]) or "first positions taken, nothing scored yet"
    lost = [m for m in missed_days(state) if m["day"] > j[-1]["day"]]
    gap = f" {len(lost)} decision day(s) lost since the last decision ({lost[-1]['day']}: {lost[-1]['reason']})." if lost else ""
    return f"Desk books (paper, daily, since {j[0]['day']}): {max(r['days'] for r in s)} scored days; {parts}.{gap} " + (f"Candidates: {', '.join(cand)}" if cand else f"First look at {tl.CHECKPOINT_DAYS[0]} days.")


def table(state: Path = STATE) -> str:
    from .fwd_desk import MIN_T_DAYS, shown_t                  # display only: a t on too few days is blank; the verdict reads summary() as before
    s = summary(state)
    rows = ["Figures before a look decide nothing.", f"{'book':14} {'days':>4} {'held':>4} {'return':>8} {'t':>6} {'turnover/day':>12}  verdict"]
    rows += [f"{r['book']:14} {r['days']:>4} {r['held']:>4} {r['total']:>+8.2%} {shown_t(r['t'], r['days'])} {r['turnover_day']:>12.2f}  {r['verdict']}" for r in s]
    rows.append(f"(t is blank on fewer than {MIN_T_DAYS} scored days)")
    return "\n".join(rows)


def tick() -> dict:
    return decide()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="all", choices=["all", "show"])
    a = ap.parse_args()
    if a.cmd == "all":
        print(json.dumps(decide(), default=str))
    print(table())
    print(status_line() or "No decision yet.")


if __name__ == "__main__":
    main()
